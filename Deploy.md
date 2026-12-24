# Cube Usage 独立域名部署

本文适用于 `cube-main`。默认分支 `main` 是每台主机独立运行的版本，接入 Cube ID 时请使用下方指定分支的克隆命令。

这条路径在管理主机上建立一个独立域名、一个 Web 实例和一个 MySQL 实例。与 Portal 共机，Web 监听 127.0.0.1:14885，数据库监听 127.0.0.1:14338。需要 Docker Compose v2 和支持 Dockerfile 挂载语法的 BuildKit。选择独立空目录作为数据盘。先在门户登记 Usage 并选择可用的数据来源，计算节点可以稍后再接入。

## 1. 安装实例接收端

在门户 **应用管理** 登记独立内网 HTTPS 地址，需要外网时同时填写公网地址。保存后打开 **接入配置**，将整份 JSON 通过受保护渠道保存到 `/root/lab/usage/access.json`，权限 0600。目录用 `install -d -m700 /root/lab/usage` 创建。以下命令在已完成 [Portal 安装](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md) 的 M 上运行。每个实例使用独立目录、域名、端口、凭据和数据卷。不要把密钥写进仓库。

```bash
APP=usage PORT=9446

set -euo pipefail
cd /root/lab
source ./site
umask 077
# APP 为本次实例目录名，PORT 为本机接收端独占的回环端口
mkdir -p "$APP"
export APP PORT
python3 - <<'PY'
from pathlib import Path
import json,os,re
p=Path(os.environ["APP"])
d=json.loads((p/"access.json").read_text())
r=d["receiver"]
kind,=r["clients"]
assert r["site"]==d["client_id"] and re.fullmatch(kind+"[a-f0-9]{20}",r["site"])
assert re.fullmatch("[a-z0-9.-]+",d["CUBE_INTERNAL_HOST"])
r["port"]=int(os.environ["PORT"])
for name,value in {"receiver.json":json.dumps(r),"oidc":d["client_secret"],"slo":r["clients"][kind],"site":r["site"],"host":d["CUBE_INTERNAL_HOST"]}.items():
    (p/name).write_text(value)
PY
export SITE=$(cat "$APP/site") HOST=$(cat "$APP/host")
bash edge/install-receiver "$APP/receiver.json" tls.crt tls.key
systemctl is-active "cube-edge-$SITE"
sed "s/9444/$PORT/g" edge/module.nginx >"/etc/nginx/$APP-module.inc"
```

## 2. 初始化 Web 和数据库

示例采用新数据库。已有台账请先导出并核对 UID 归属，不要对旧库执行首装步骤。配置文件写在 `src/Usage/config.yaml`。多台账应为各实例分配独立父目录，避免 `../unified`、节点目录及卷名冲突。

```bash
git clone --branch cube-main --single-branch https://github.com/adm-cube-infra/Usage.git src/Usage
python3 - <<'PY'
import os,json,yaml
from pathlib import Path
p=Path("src/Usage")
d=json.loads(Path("usage/access.json").read_text())
c=yaml.safe_load((p/"config.example.yaml").read_text())
c["site"]=yaml.safe_load(Path("src/Portal/config.yaml").read_text())["site"]
c["web"].update(project="usage",host=d["CUBE_INTERNAL_HOST"],external_host=d.get("CUBE_EXTERNAL_HOST",""),etc="/root/lab/unified",release="cube-cluster")
c["database"]["data"]="/var/lib/adm-accounting/mysql"
Path("usage/summary").write_text(d["summary_token"])
Path("usage/bindings").write_text(d["binding_token"])
c["cube"].update(client=d["client_id"],issuer_slug=d["client_id"],
    edge_path="/var/lib/cube-edge-"+d["client_id"]+"/local",
    slo_token_file="/root/lab/usage/slo",oidc_secret_file="/root/lab/usage/oidc",
    binding_token_file="/root/lab/usage/bindings",
    summary_token_file="/root/lab/usage/summary")
c["collector"]["discover_active_uids"]=True
(p/"config.yaml").write_text(yaml.safe_dump(c,allow_unicode=True))
PY
python3 src/Usage/configure.py --config "$BASE/src/Usage/config.yaml" --output "$BASE/cluster"
cd cluster
mkdir -p ../unified/secrets /var/lib/adm-accounting/mysql
cp secrets/{oidc,iam-summary,iam-bindings} ../unified/secrets/
for k in root portal report monitor csrf collector;do
  test -s "../unified/secrets/$k" || openssl rand -hex 32 >"../unified/secrets/$k"
done
chgrp 10001 ../unified/secrets/{portal,report,monitor,csrf,oidc,iam-summary,iam-bindings}
chmod 440 ../unified/secrets/{portal,report,monitor,csrf,oidc,iam-summary,iam-bindings}
python3 - <<'PY'
import os,yaml,json
from pathlib import Path
p=Path('compose.cube.yaml')
c=yaml.safe_load(p.read_text())
w=c["services"]["web"]
d=json.loads(Path('../usage/access.json').read_text())
assert w["environment"]["CUBE_ISSUER"]==d["issuer"]
assert w["environment"]["CUBE_CLIENT"]==d["client_id"]
s=p.read_text().replace('../ca.crt:/cube.crt','/etc/ssl/certs/ca-certificates.crt:/cube.crt')
s=s.replace('  web:\n','  web:\n    extra_hosts: ["'+os.environ["ID"]+':'+os.environ["M"]+'"]\n')
p.write_text(s)
PY
set -a; source .env; set +a
docker compose config --quiet
docker compose up -d --wait db
python3 scripts/bootstrap_db.py
python3 scripts/cluster_schema.py
# Debian 13 的 docker.io 软件包另装 Buildx。Docker 官方源使用 docker-buildx-plugin。
if ! docker buildx version; then
  apt-get update
  apt-get install -y docker-buildx
  docker buildx version
fi
# 需代理访问 Docker Hub 时，构建客户端也要保留 HTTPS_PROXY，供 Buildx 获取匿名令牌。
DOCKER_BUILDKIT=1 docker compose build web
```

### PyPI 受限时准备离线包

默认在线安装。离线部署时，在上面的构建命令前暂停。在能访问 PyPI 的 Debian 13 amd64、Python 3.13 环境中，进入同一提交的 Usage 仓库根目录，用空目录下载 Web 和采集端的完整依赖。按仓库清单检查文件名及 SHA-256。

```bash
set -euo pipefail
wheelhouse=$(mktemp -d)
python3 -m pip download --only-binary=:all: -d "$wheelhouse" \
  -c requirements-constraints.txt -r requirements-web.txt -r requirements-collector.txt
(cd "$wheelhouse" && sha256sum -c -) <deploy/wheels.sha256
echo "$wheelhouse"
```

将校验过的目录内容复制到 M **已生成的** `/root/lab/cluster/deploy/wheels/` 下，回到 cluster 目录执行上面的构建命令。Dockerfile 发现任意 wheel 就会校验整份清单并禁止联网。更换平台需要重新生成和审核清单。计算节点无法访问 PyPI 时，同一批文件也可复制到各节点的 `/root/wheels/`，在第 5 节安装采集器之前执行 `export PIP_NO_INDEX=1 PIP_FIND_LINKS=/root/wheels`。此方法仍需要 Docker 基础镜像和系统软件包。

## 3. 配置已接入的计算节点

此节以通过 [Compute](https://github.com/adm-cube-infra/Compute/blob/main/Deploy.md) 接入的 c1 为例。没有节点时先执行 `docker compose up -d --wait web`，跳过清单和采集步骤，仍然执行下节重置密码和发布网页的命令。添加节点时再回来配置。`topology.py` 不接受空清单。清单按门户实际节点填写，`usageGid` 是部署清单的标志字段，须使用预留的组号。

```bash
cd /root/lab/cluster
cat >/usr/local/bin/live.py <<'PY'
import json
import sys
from pathlib import Path

p = Path.home() / "live"
for line in sys.stdin.buffer:
    if len(line) > 1048576:
        break
    data = json.loads(line)
    if not isinstance(data.get("at_us"), int):
        break
    f = p / "next"
    f.write_bytes(line)
    f.chmod(0o640)
    f.replace(p / "snapshot.json")
PY
chmod 755 /usr/local/bin/live.py
cat >applications.json <<'JSON'
[{"id":"c1","host":"192.0.2.11","title":"计算节点 1","usageGid":32080}]
JSON
editor applications.json
python3 scripts/topology.py render
python3 scripts/topology.py nodes
```

每个节点在 M 创建 `install -d -m700 /root/lab/c1`，通过已核验主机密钥的运维通道将节点的 `/root/lab/pre-cache/stream.pub` 复制到该目录。不要复制私钥。逐台执行以下命令，c2 对应 usage2。严格使用实际来源 IP，并保留节点对应的独立采集密钥。

```bash
cd /root/lab/cluster
n=c1
ip=192.0.2.11
u=usage1
test -s "../$n/stream.pub"
ssh-keygen -lf "../$n/stream.pub"
pub=$(cut -d' ' -f1,2 "../$n/stream.pub")
getent passwd "$u" >/dev/null && { echo "转发账号已存在，请核对"; exit 1; }
useradd -r -M -d "/home/$u" -s /bin/sh "$u"
install -d -m755 "/home/$u" "/home/$u/.ssh" "/home/$u/live"
printf 'from="%s",restrict,port-forwarding,permitopen="127.0.0.1:14338",command="/usr/bin/python3 /usr/local/bin/live.py" %s\n' "$ip" "$pub" >"/home/$u/.ssh/authorized_keys"
chmod 644 "/home/$u/.ssh/authorized_keys"
install -d -o "$u" -g 10001 -m2750 "../$n/live"
echo "/root/lab/$n/live /home/$u/live none bind 0 0" >>/etc/fstab
mount "/home/$u/live"
install -d -m700 "../$n/secrets"
test -s "../$n/secrets/collector" || openssl rand -hex 32 >"../$n/secrets/collector"
```

## 4. 网站与个人摘要

首批节点执行 seed 一次，验证账号、挂载和数据库节点一致。之后新增节点执行 `python3 scripts/topology.py render` 和 `python3 scripts/topology.py prepare c2`，重新创建 Web 服务，在台账管理页启用新节点，再执行 verify。重复渲染时保留所有已启用节点。

```bash
cd /root/lab/cluster
python3 scripts/topology.py seed
python3 scripts/topology.py verify
sed -i 's/compose.cube.yaml/compose.override.yaml/' .env
set -a;source .env;set +a
docker compose config --quiet
docker compose up -d --wait web
docker compose exec web python -m adm_accounting.manage reset-password
cat >/etc/nginx/usage-extra.inc <<'NGINX'
location = /internal/cube-bindings {
  allow @M@; deny all;
  proxy_set_header Host $host;
  proxy_pass http://127.0.0.1:14885;
}
location = /internal/personal-usage {
  allow @M@; deny all;
  proxy_set_header Host $host;
  proxy_pass http://127.0.0.1:14885;
}
location ^~ /internal/ {return 404;}
NGINX
sed -i "s/@M@/$M/g" /etc/nginx/usage-extra.inc
bash ../app-proxy usage 14885
```

## 5. 在节点启动采集

在 M 上从 `/root/lab/cluster` 打包采集代码，使用经过主机密钥校验的维护通道传送。示例中的 `root@计算节点` 可替换成现有管理账号并通过 sudo 安装，不需要开放新的 root 远程登录。采集器模板在 `src/Usage/config.yaml` 中配置，GPU 按驱动选择，沐曦探针参阅 `scripts/build-metax.sh`。

```bash
cd /root/lab/cluster
n=c1
target=root@192.0.2.11
ssh "$target" 'install -d -m700 /root/lab/pre-cache/collector /etc/adm-accounting/secrets'
tar cf - adm_accounting requirements-collector.txt -C deploy collector.toml -C systemd accounting-collector.service |
  ssh "$target" 'tar xf - -C /root/lab/pre-cache/collector'
ssh "$target" 'install -m600 /dev/stdin /etc/adm-accounting/secrets/collector' <"../$n/secrets/collector"
```

在目标计算节点以 root 执行。确认已有转发配置中的目标 IP 和端口指向台账所在主机。

```bash
set -euo pipefail
umask 077
cd /root/lab/pre-cache
n=$(cat /etc/cube-node)
d=/etc/adm-accounting
test -s "$d/secrets/collector"
install -m600 stream "$d/stream"
install -m600 /etc/cube-push/hosts "$d/hosts"
printf 'ADM_NODE_ID=%s\nADM_DB_PORT=14336\n' "$n" >"$d/collector.env"
sed "s/CUSER@/usage${n#c}@/" cube-compute/join/forward.service >/etc/systemd/system/cube-forward.service
install -d -m755 /opt/adm-accounting/current /var/lib/adm-accounting/live
cp -r collector/adm_accounting /opt/adm-accounting/current/
python3 -m venv /opt/adm-accounting/current/.venv
/opt/adm-accounting/current/.venv/bin/pip install -r collector/requirements-collector.txt
install -m600 collector/collector.toml "$d/collector.toml"
install -m644 collector/accounting-collector.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cube-forward accounting-collector
systemctl is-active cube-forward accounting-collector
journalctl -u accounting-collector -u cube-forward -n 25 --no-pager
```

最后在门户启用应用、授权并登录。确认 `/auth/cube` 回到台账首页，M 上 `/root/lab/c1/live/snapshot.json` 时间更新，管理页可以查看实时状态。历史数据需要完成账号与节点身份关联并等采集落库。个人中心显示“暂无可查看的计算节点”时先检查关联。若摘要出现 403，检查应用授权、实例的 summary_token 和内网 Nginx 来源规则。升级时先备份数据库、数据卷实际路径、所有 secrets 和 .env，不要删除卷。

## 6. 验收个人报表

使用已获授权的测试成员首次登录该台账。IAM 超级管理员在门户打开 **身份关联**，选择此成员和对应台账的 **计算节点记录**，按 UID 搜索并同时核对节点、用户名和记录时间。预览后输入该成员的用户名确认。每个节点、每个实例单独操作。回到成员的个人台账刷新，核对可见节点和报表。停止共享会收回查询权，历史归属仍保留。

仅已启用的实例显示关联入口。关联请求走实例内网 HTTPS，须允许 M 到达 `/internal/cube-bindings`，保持外网 `/internal/` 禁止访问。实例接入配置中的 `binding_token` 单独挂载给 Web，不能拿摘要令牌替代。旧接入文件没有该项时，更新 Portal 后从门户重新导出该实例的配置。

## 7. 调整管理范围与升级

使用相同版本的 Portal 和站点接收端。在应用管理里选择该实例的管理范围，默认手动勾选，可留空或跟随全部计算节点。门户先下发范围，MySQL 提交后再确认策略副本。未收到范围时，Cube 登录看不到节点。请勿手动填写 `cube_scope`。

已有集群先暂停变更并备份，在已配置的 cluster 目录运行 `python3 scripts/bootstrap_db.py` 追加 `004_cube_scope` 和数据库授权，保留已有迁移记录及密码文件。重建 Web 和接收端，检查 `iam-bindings` 挂载，恢复推送前确认首次同步的范围。范围外的 Cube 账号记录共享将清除，历史归属、独立账号及采集不变。重新加入需要重新共享。用成员、单节点管理员、台账全局管理员分别核对页面、导出、监控和个人汇总。回滚前暂停推送，使用同一时间点的授权版本和业务库备份。

## 上线后的地址与密钥变更

接收端使用与 Portal 同版的完整 `edge/` 目录。安装器会在 `/etc/cube-edge/<实例 ID>/app-path` 保存接入目录的绝对路径，并安装 `site_keys.py`。保留接入目录的 `access.json`、`site`、`receiver.json` 和凭据文件，目录仅限 root 写入。每个实例单独建目录和 Compose 项目。已有实例升级时，用原监听端口执行本文的 install-receiver 步骤，异机还需重新安装 [Portal 的受限 SSH 接收程序](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md)。

1. 先让应用进入维护并等待策略生效。轮换会重建业务 Web 容器，提前通知使用者。
2. 在应用管理中点击“轮换接入密钥”。管理端根据实例 ID 分发 OIDC、推送、统一退出和身份关联密钥，台账另有摘要密钥。若显示同步中，检查 `cube-policy`、`cube-cert@*` 和接收端日志。请勿用旧接入配置覆盖更新后的文件。
3. 换网址时，先更新 DNS、证书、业务站点的 URL 配置和反代，再点“变更地址”。接收端默认使用新内网入口的 `/cube-module/snapshot`。重新核对接入配置，更新站点保存的回调和主机名。仅改变同一域名的解析时无需轮换。
4. 启用并等待生效，用新浏览器会话从门户访问服务，检查已有业务数据及统一退出。

参考部署将 cluster、unified 和接入目录置于同一父目录。接入密钥与节点采集口令分开管理。轮换采集口令后检查最新快照及入库时间。

管理节点域名变化时，CUBE_ISSUER 必须更新为当前 OIDC 发行者，浏览器跳转使用的内网域名和后缀也需同步。仅同一身份目录、同一实例迁址时将 `cube.account_namespace` 设为第一次部署的完整 issuer，以保持账号关联。新装留空。该配置不改变令牌的签发者校验，不可用于跨目录合并账号。
