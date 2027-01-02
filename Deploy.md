# Cube Usage 独立域名部署

## 页脚文字

在本站的 `config.yaml` 顶层设置以下可选字段。留空时右侧只显示双时钟。重新生成并部署配置后生效。

```yaml
footer_text: "实验室计算平台"
```

服务器时钟显示北京时间，本地时钟取浏览器设备的时间和 UTC 偏移。两者都显示日期，页面每秒更新，无需轮询服务器。

## 使用 GHCR 预构建镜像

Linux AMD64 和 ARM64 共用一个索引。Docker 在拉取时自动选择本机架构。本文使用镜像版本 `v0.1.0-rc.17`，对应 [源码提交](https://github.com/adm-cube-infra/Usage/commit/fd330647daa8232633e070a9469628fbf47fa536)。

按下文完成实例登记、配置和数据库初始化。跳过构建 Web 镜像的步骤，在 cluster/compose.yaml 的 web 服务使用表中完整摘要替换原 image 值，使用 docker compose up -d --no-build --pull never --wait web 启动。数据库、采集器和转发服务的安装照常执行。源码升级时先还原本地 image 名称，避免给固定摘要构建新镜像。

| Compose 服务 | 固定镜像 |
|---|---|
| web | `ghcr.io/adm-cube-infra/cube-usage@sha256:6d743c991e67aca643c8682632e64ac9823ff74d10cbf47cef68ce00af606647` |

在目标 Docker 主机执行。

```sh
set -eu
unset DOCKER_DEFAULT_PLATFORM
image=ghcr.io/adm-cube-infra/cube-usage@sha256:6d743c991e67aca643c8682632e64ac9823ff74d10cbf47cef68ce00af606647
docker pull "$image"
test "$(docker image inspect "$image" --format '{{.Os}}/{{.Architecture}}')" = "$(docker version --format '{{.Server.Os}}/{{.Server.Arch}}')"
test "$(docker image inspect "$image" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = fd330647daa8232633e070a9469628fbf47fa536
```

源码构建与 GHCR 路径二选一。已有站点先备份数据库、数据目录和 Compose 文件，保留旧镜像。检查数据库兼容后再切换，失败时恢复旧 image 引用并用 --no-build --pull never 重建对应服务。参考部署可以使用[切换与回滚工具](https://github.com/adm-cube-infra/Docs/blob/main/deployment/ghcr.md)。

发布者在 [Cube images](https://github.com/adm-cube-infra/Usage/actions/workflows/cube-images.yml) 中手动选择 `cube-main`，填写新的版本号。构建成功后从发布摘要取得索引和提交号，验证匿名拉取，再更新本文和 Docs 的 images.lock。普通推送不触发构建。

本文适用于默认分支 `cube-main`。`main` 是每台主机独立运行的版本，接入 Cube ID 时请使用下方指定分支的克隆命令。

此流程在业务主机 W 建立一个独立域名、一个 Web 实例和一个 MySQL 实例。W 可与管理机 M 共机，也可使用另一台机器。Web 监听 127.0.0.1:14885，数据库监听 127.0.0.1:14338。需要 Docker Compose v2 和支持 Dockerfile 挂载语法的 BuildKit。MySQL 放在系统盘的 `/var/lib/adm-accounting/mysql`，首装使用独立空目录。先在门户登记 Usage 并选择可用的数据来源，计算节点可以稍后再接入。

## 1. 安装实例接收端

在 M 完成 [Portal 安装](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md)。下文第 1 至 4 节在 W 的同一个 root Bash 终端执行。共机时 W 即 M。异机时先按 Portal 手册准备 W 的 Nginx、Docker、Compose、Python 3 和 python3-yaml，放置同版本 `edge/` 和 `app-proxy`。主机间连通要求如下。

- W 的 `/root/lab/site` 导出 `BASE=/root/lab`、`IN`、`OUT`、`SUFFIX`、`ID`、`M`、`MGMT`、`WEB_IP` 和 `WEB_HOST`。保留 M 的管理 IP、管理域名和认证域名。仅 `WEB_IP` 和 `WEB_HOST` 指向 W 的内网 IPv4 和稳定内网域名。W 使用自己的 `web.crt` 与 `web.key`，覆盖台账域名。不要复制 M 的私钥或 Portal 私密配置。
- 让 W 的 ID 和管理域名解析到 M，M 和计算节点的台账内网域名解析到 W。M 可以访问 W 的内部 HTTPS 及受限 SSH。W 可以访问 M 的认证与统一退出 HTTPS。允许计算节点访问 W 的内网 SSH 22。无需对外暴露 MySQL。
- 异机先按 Portal 手册准备 M 的 `web_trust` 映射、W 的主机公钥校验和受限接收端，M 只需向 W 提供 `ca.crt` 与 `web.pub` 公共部分。如尚未生成站点 trust.pem，下方脚本在安装接收端后生成。示例 Web 容器名是 `usage-web-1`，改变 Compose 项目名时一并调整。

在门户 **应用管理** 登记独立内网 HTTPS 地址，需要外网时同时填写公网地址。保存后打开 **接入配置**，将整份 JSON 通过受保护渠道保存到 `/root/lab/usage/access.json`，权限 0600。目录用 `install -d -m700 /root/lab/usage` 创建。每个实例使用独立目录、域名、端口、凭据和数据卷。不要把密钥写进仓库。

```bash
APP=usage

set -euo pipefail
cd /root/lab
source ./site
export WEB_IP=${WEB_IP:-$M}
umask 077
# APP 为本次实例目录名，接收端自动创建实例专用的 Unix Socket
mkdir -p "$APP"
export APP
python3 - <<'PY'
from pathlib import Path
import json,os,re
p=Path(os.environ["APP"])
d=json.loads((p/"access.json").read_text())
r=d["receiver"]
kind,=r["clients"]
assert kind=="usage" and r["site"]==d["client_id"] and re.fullmatch(kind+"[a-f0-9]{20}",r["site"])
assert re.fullmatch("[a-z0-9.-]+",d["CUBE_INTERNAL_HOST"])
for name,value in {"receiver.json":json.dumps(r),"oidc":d["client_secret"],"slo":r["clients"][kind],"site":r["site"],"host":d["CUBE_INTERNAL_HOST"]}.items():
    (p/name).write_text(value)
PY
export SITE=$(cat "$APP/site") HOST=$(cat "$APP/host")
bash edge/install-receiver "$APP/receiver.json"
if [[ $WEB_IP != "$M" ]]; then
  if [[ ! -s /etc/cube-edge/$SITE/trust.pem ]]; then
    bash edge/install-web-trust "$SITE" usage-web-1 ca.crt web.pub "$ID"
  fi
  export USAGE_CA=/etc/cube-edge/$SITE/trust.pem
else
  export USAGE_CA=/etc/ssl/certs/ca-certificates.crt
fi
test -s "$USAGE_CA"
systemctl is-active "cube-edge-$SITE"
test -S "/run/cube-edge-$SITE/snapshot.sock"
sed "s/@SITE@/$SITE/g;s/@MGMT@/$M/g" edge/module.nginx >"/etc/nginx/$APP-module.inc"
```

## 2. 初始化 Web 和数据库

示例采用空白数据库。站点独立的 `instance-key` 在本机生成，备份时与数据库分开保管。`cube.instance` 必须取自该应用的接入配置。首次初始化将站点 UUID 及密钥验证值写入数据库。后续 Web 服务、采集账号配置和运维工具会核对绑定，挂错数据卷或密钥时停止操作。恢复原实例必须同时恢复原 UUID、实例密钥和数据库，接入密钥轮换时不要重新生成实例密钥。已有台账请先导出并核对 UID 归属，不要对旧库执行首装步骤。配置文件写在 `src/Usage/config.yaml`。多台账应为各实例分配独立父目录，避免 `../unified`、节点目录及卷名冲突。

```bash
git clone --branch cube-main --single-branch https://github.com/adm-cube-infra/Usage.git src/Usage
python3 - <<'PY'
import os,json,yaml
from pathlib import Path
p=Path("src/Usage")
d=json.loads(Path("usage/access.json").read_text())
c=yaml.safe_load((p/"config.example.yaml").read_text())
env=os.environ
c["site"].update(management_ip=env["MGMT"], internal_domain=env["IN"],
                 external_domain=env["OUT"], host_suffix=env["SUFFIX"])
c["cube"]["ca_path"]=env["USAGE_CA"]
c["web"].update(project="usage",host=d["CUBE_INTERNAL_HOST"],external_host=d.get("CUBE_EXTERNAL_HOST",""),etc="/root/lab/unified",release="cube-cluster")
c["database"]["data"]="/var/lib/adm-accounting/mysql"
Path("usage/summary").write_text(d["summary_token"])
Path("usage/bindings").write_text(d["binding_token"])
c["cube"].update(instance=d["instance"],client=d["client_id"],issuer_slug=d["client_id"],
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
for k in root portal report monitor csrf collector instance-key;do
  test -s "../unified/secrets/$k" || openssl rand -hex 32 >"../unified/secrets/$k"
done
chgrp 10001 ../unified/secrets/{portal,report,monitor,csrf,oidc,iam-summary,iam-bindings,instance-key}
chmod 440 ../unified/secrets/{portal,report,monitor,csrf,oidc,iam-summary,iam-bindings,instance-key}
python3 - <<'PY'
import os,yaml,json
from pathlib import Path
p=Path('compose.cube.yaml')
c=yaml.safe_load(p.read_text())
w=c["services"]["web"]
d=json.loads(Path('../usage/access.json').read_text())
assert w["environment"]["CUBE_ISSUER"]==d["issuer"]
assert w["environment"]["CUBE_CLIENT"]==d["client_id"]
assert d["instance"] in Path(".env").read_text()
assert os.environ["USAGE_CA"]+":/cube.crt:ro" in w["volumes"]
s=p.read_text()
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

### AMD64 和 ARM64 离线依赖

默认在线安装。需要离线安装时，在能访问 PyPI 的机器上准备 Python 3.13 和 pip。进入与部署端**同一分支、同一提交**的仓库根目录，按目标机架构执行下面的命令。下载机可以使用另一种架构。

```bash
set -euo pipefail
arch=arm64  # x86_64 目标填 amd64，aarch64 目标填 arm64
wheelhouse=$(mktemp -d)
python3 deploy/wheelhouse.py download "$wheelhouse" --arch "$arch"
echo "$wheelhouse"
```

工具只下载适用于 Debian 13 和 CPython 3.13 的二进制包及纯 Python 包，按 `deploy/wheels.amd64.sha256` 或 `deploy/wheels.arm64.sha256` 核对文件名和摘要。目标机校验时省略 `--arch`，由当前系统选择清单。每个目录只放一种架构、一份完整的 Web 和采集端依赖。遇到多余、缺失、损坏或异构文件时改用干净目录重新准备。离线包不含 Docker 基础镜像、系统依赖、GPU 驱动或厂商 SDK。GPU 支持需在对应架构的实际设备上验证。

在上节 Web 构建前暂停，将符合 Web 目标架构的全部 wheel 复制到 W **已生成的** `/root/lab/cluster/deploy/wheels/`。执行 `cd /root/lab/cluster` 和 `python3 deploy/wheelhouse.py verify deploy/wheels`，再执行上节构建命令。Dockerfile 检测到离线文件后会在目标镜像内重新校验并禁用 PyPI。若使用异构计算节点，按计算节点架构另行准备并复制到该节点的 `/root/wheels/`，按第 5 节安装。使用 `scripts/send-release.sh` 分发时，`ADM_WHEELHOUSE` 指向下载目录，跨架构时另设 `ADM_TARGET_ARCH=arm64` 或 `amd64`。

## 3. 配置已接入的计算节点

此节以通过 [Compute](https://github.com/adm-cube-infra/Compute/blob/main/Deploy.md) 接入的 c1 为例。没有节点时，在下方编辑步骤将清单改为 `[]`，照常执行 render、nodes 和第 4 节。跳过转发账号和第 5 节，添加节点时再回来配置。清单按门户登记的实际节点填写。每个 `instance` 是该计算节点的完整 UUID，在目标机器执行 `cat /etc/cube-node-uuid` 核对。不要填写台账实例的 UUID。`usageGid` 是部署清单的标志字段，须使用预留的组号。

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
[{"id":"c1","instance":"填写计算节点 UUID","host":"192.0.2.11","title":"计算节点 1","usageGid":32080}]
JSON
editor applications.json
python3 scripts/topology.py render
python3 scripts/topology.py nodes
```

每个节点在 W 创建 `install -d -m700 /root/lab/c1`，通过已核验主机密钥的运维通道将节点的 `/root/lab/pre-cache/stream.pub` 复制到该目录。不要复制私钥。逐台执行以下命令，c2 对应 usage2。严格使用实际来源 IP，并保留节点对应的独立采集密钥。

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
if [[ $WEB_IP != "$M" ]]; then
  docker inspect usage-web-1 --format '{{range .Mounts}}{{if eq .Destination "/cube.crt"}}{{.Source}} {{.RW}}{{end}}{{end}}' |
    grep -Fx "$USAGE_CA false"
  cd /root/lab
  if [[ ! -e /etc/cube-addresses.yaml ]]; then
    bash edge/install-addresses web "$MGMT" "$M" "$ID" "$WEB_HOST" "$WEB_IP"
  fi
fi
```

## 5. 在节点启动采集

在 W 上从 `/root/lab/cluster` 打包采集代码，使用经过主机密钥校验的维护通道传送。示例中的 `root@计算节点` 可替换成现有管理账号并通过 sudo 安装，不需要开放新的 root 远程登录。采集器模板在 `src/Usage/config.yaml` 中配置，GPU 按驱动选择，沐曦探针参阅 `scripts/build-metax.sh`。

本例使用默认端口，计算节点本地 14336 转到 W 的回环 14338。异机使用 Usage 内网域名和 W 的 SSH 主机公钥。维护通道应使用独立的运维凭据。若 W 无权直接 SSH 到计算节点，在已授权的管理终端中转同一批文件，无需把 M 的私钥复制到 W。先在 W 控制台核对 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 的指纹。只传公钥。计算节点应已安装支持 `usage-host` 的 Compute 地址刷新程序，旧节点需先按相同配置升级该程序。共机使用原管理机主机公钥。

```bash
cd /root/lab/cluster
n=c1
target=root@192.0.2.11
ssh "$target" 'install -d -m700 /root/lab/pre-cache/collector /etc/adm-accounting/secrets'
if [[ $WEB_IP != "$M" ]]; then
  printf '%s %s\n' "$(cat ../usage/host)" "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" >"../$n/endpoint"
else
  echo management >"../$n/endpoint"
fi
ssh "$target" 'install -m600 /dev/stdin /root/lab/pre-cache/collector/endpoint' <"../$n/endpoint"
tar cf - adm_accounting requirements-collector.txt requirements-constraints.txt scripts/collector_forward.py -C deploy wheelhouse.py wheels.amd64.sha256 wheels.arm64.sha256 collector.toml -C systemd accounting-collector.service |
  ssh "$target" 'tar xf - -C /root/lab/pre-cache/collector'
ssh "$target" 'install -m600 /dev/stdin /etc/adm-accounting/secrets/collector' <"../$n/secrets/collector"
```

在目标计算节点以 root 执行。确认已有转发配置中的目标主机名或 IP 和端口指向台账所在主机。离线安装时先执行 `export ADM_WHEELHOUSE=/root/wheels`。

```bash
set -euo pipefail
umask 077
cd /root/lab/pre-cache
n=$(cat /etc/cube-node)
node_uuid=$(cat /etc/cube-node-uuid)
d=/etc/adm-accounting
test -s "$d/secrets/collector"
install -m600 stream "$d/stream"
tmp=$(mktemp -d)
python3 collector/scripts/collector_forward.py "$tmp"
if [[ -s $tmp/usage-host ]]; then
  grep -q 'usage-host' /usr/local/lib/cube-node/addresses.py
  getent ahostsv4 "$(cat "$tmp/usage-host")"
  ssh-keygen -lf "$tmp/hosts"
fi
(
  flock -x 9
  install -m600 "$tmp/hosts" "$d/hosts"
  install -m644 "$tmp/cube-forward.service" /etc/systemd/system/cube-forward.service
  if [[ -s $tmp/usage-host ]]; then
    install -m600 "$tmp/usage-host" "$d/usage-host"
  else
    rm -f "$d/usage-host"
  fi
) 9>/run/cube-addresses.lock
rm -r -- "$tmp"
printf 'ADM_NODE_ID=%s\nADM_NODE_UUID=%s\nADM_COMPUTE_POLICY=1\nADM_DB_PORT=14336\n' "$n" "$node_uuid" >"$d/collector.env"
install -d -m755 /opt/adm-accounting/current /var/lib/adm-accounting/live
cp -r collector/adm_accounting /opt/adm-accounting/current/
python3 -m venv /opt/adm-accounting/current/.venv
if [[ -n ${ADM_WHEELHOUSE:-} ]]; then
  python3 collector/wheelhouse.py verify "$ADM_WHEELHOUSE"
  export PIP_NO_INDEX=1 PIP_FIND_LINKS="$ADM_WHEELHOUSE"
fi
/opt/adm-accounting/current/.venv/bin/pip install -c collector/requirements-constraints.txt -r collector/requirements-collector.txt
install -m600 collector/collector.toml "$d/collector.toml"
install -m644 collector/accounting-collector.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable cube-forward accounting-collector
systemctl restart cube-forward accounting-collector
systemctl start cube-addresses.service
systemctl is-active cube-forward accounting-collector
journalctl -u accounting-collector -u cube-forward -n 25 --no-pager
```

最后在门户启用应用、授权并登录。确认 `/auth/cube` 回到台账首页，W 上 `/root/lab/c1/live/snapshot.json` 时间更新，管理页可以查看实时状态。历史数据需要完成账号与节点身份关联并等采集落库。个人中心显示“暂无已关联的个人用量记录”时，检查当前台账范围内是否有本人可查询的记录。若摘要出现 403，检查应用授权、实例的 summary_token 和内网 Nginx 来源规则。升级时先备份数据库、数据卷实际路径、所有 secrets 和 .env，不要删除卷。

异机的 `/etc/adm-accounting/usage-host` 记录台账域名，`/etc/adm-accounting/hosts` 固定 W 的 SSH 主机公钥。管理机换 IP 时，计算节点会单独更新管理通道，保留 W 的转发目标。W 换 IP 时，修改 W 的网卡及相关 DNS 记录，等解析生效后在计算节点重启 `cube-forward` 并检查采集。计算节点自身换 IP 时，核对 W 的 `cluster/applications.json` 和相应转发账号的 `from=` 同步使用新来源 IP。轮换采集凭据时需单独核对 W 的授权公钥和数据库账号，管理机本地文件不能代表异机已更新。

## 6. 验收个人报表

使用已获授权的测试成员首次登录该台账。新建的原生 SSH 账号按下文自动关联。迁入账号及历史记录由 IAM 超级管理员在门户打开 **身份关联**，选择此成员和对应台账的 **计算节点记录**，按 UID 搜索并同时核对节点、用户名和记录时间。预览后输入该成员的用户名确认。每个节点、每个实例单独操作。回到成员的个人台账刷新，核对可见节点和报表。停止共享会收回查询权，历史归属仍保留。

仅已启用的实例显示关联入口。关联请求走实例内网 HTTPS，须允许 M 到达 `/internal/cube-bindings`，保持外网 `/internal/` 禁止访问。实例接入配置中的 `binding_token` 单独挂载给 Web，不能拿摘要令牌替代。旧接入文件没有该项时，更新 Portal 后从门户重新导出该实例的配置。

## 7. 调整管理范围与升级

使用相同版本的 Portal 和站点接收端。在应用管理里选择该实例的管理范围，默认手动勾选，可留空或跟随全部计算节点。门户先下发范围，MySQL 提交后再确认策略副本。未收到范围时，Cube 登录看不到节点。请勿手动填写 `cube_scope`。

已有集群升级见下节。重建 Web 和接收端，检查 `iam-bindings` 挂载，恢复推送前确认首次同步的范围。范围外的 Cube 账号记录共享将清除，历史归属、独立账号及采集不变。重新加入需要重新共享。用成员、单节点管理员、台账全局管理员分别核对页面、导出、监控和个人汇总。回滚前暂停推送，使用同一时间点的授权版本和业务库备份。

### 已绑定 UUID 的集群启用稀疏零值

备份后在维护窗口暂停采集与 Web，更新 `cluster/db/migrations`、`cluster/scripts` 和应用源码。在原集群目录加载原实例的 `.env`，依次执行 `python3 scripts/bootstrap_db.py`、`python3 scripts/cluster_schema.py`。迁移 `005_zero_coverage` 新建覆盖表，第二步建立节点隔离视图并补齐现有采集、报表和监控账号权限。先升级 Web 再启用新采集器。旧的非稀疏批次和待发队列可直接读取，无需改写历史。

核对 `accounting.node_zero_coverage` 的新批次、节点 UUID 和覆盖时长。同一批次实测全零的用户指标应仅有覆盖记录，用户汇总与趋势仍显示零。检查未知 GPU 利用率留空、部分覆盖保留质量标记及队列持续消化。旧版 Web 不能展开新覆盖记录，旧采集器也不能回放新格式队列。回退前停写并保留数据库与队列的一致备份，禁止直接用旧版清空待发批次。

## 8. 从已有集群升级至 UUID 版本

以下步骤用于已应用 `004_cube_scope`、尚未绑定站点 UUID 的 Cube 集群。单机独立版保留原卷，先规划人工迁移。在门户安排维护，停止策略和接入变更。先在每台计算节点停止 `accounting-collector` 和 `cube-forward`，在站点目录执行 `docker compose stop web`。备份数据库、配置及各机的 `/var/lib/adm-accounting`。预留数据表改写和索引重建的空间。MySQL DDL 分步生效，失败时不要混用新旧程序和表结构。

1. 核对旧节点的主机公钥、登记编号、历史记录以及门户内的 UUID。在 `applications.json` 每条记录加入相应的 `instance`。单独建立可信映射文件 `/root/verified-nodes.json`，格式为 `{"c1":"完整 UUID","c2":"完整 UUID"}`，覆盖数据库中所有曾用节点编号。若旧编号曾重复使用或来源无法确认，保留原始数据待核对，停止升级。程序不按 IP 或名称推断归属。
2. 用同一版本的源码更新 `cluster/adm_accounting`、`cluster/scripts`、`cluster/db/migrations`、门户接收端和节点采集程序。按第 2 节在站点的 `config.yaml` 填写 `cube.instance`，在新目录渲染配置。复核保留旧客户端凭据、站点地址、容器和卷名。将新的 `CUBE_INSTANCE_UUID` 写入原 `.env`，将下面两项合并到原 `compose.cube.yaml` 的 `services.web` 下。

```yaml
environment:
  CUBE_INSTANCE_UUID: ${CUBE_INSTANCE_UUID:?set cube.instance}
volumes:
  - ${ADM_ETC}/secrets/instance-key:/run/adm/instance-key:ro
```

3. 在站点上执行下列命令。仅首次绑定旧库时使用 `--adopt`。已有绑定不能被覆盖，无法验证的映射须先人工复核。更早版本先使用原版完成 `004_cube_scope` 迁移。

```bash
cd /root/lab/cluster
set -euo pipefail
umask 077
set -a; source .env; set +a
key="$ADM_ETC/secrets/instance-key"
test -s "$key" || openssl rand -hex 32 >"$key"
chgrp 10001 "$key"
chmod 440 "$key"
python3 scripts/topology.py render
docker compose config --quiet
docker compose build web
python3 scripts/cluster_schema.py --adopt /root/verified-nodes.json
python3 scripts/topology.py verify
docker compose up -d --no-deps --wait web
```

4. 在每台已核对且尚未启动新版采集器的原计算节点上执行下列命令。节点首次接入和删除后重新登记均跳过导入操作。只有同一台原节点的旧队列允许显式导入一次。迁移保留未发送批次编号、UID 身份与采样窗口，旧队列文件保持原样。

```bash
cd /opt/adm-accounting/current
set -euo pipefail
n=$(cat /etc/cube-node)
uid=$(cat /etc/cube-node-uuid)
.venv/bin/python -m adm_accounting.adopt_spool "$n" "$uid"
systemctl start cube-forward accounting-collector
systemctl is-active cube-forward accounting-collector
```

5. 核对上传快照的 `node_uuid`、时间和写入状态。门户重新下发台账范围后，按权限复核个人汇总、记录归属和导出。回退时先停用写入，恢复同一时点的数据库、旧采集状态、配置、授权和程序。不要将来自旧机器的队列复制给新 UUID。

## 9. 节点移除与历史访问

门户将节点永久移除后，站点停用转发公钥、采集及监控凭据，保留原节点的只读统计。全局台账管理员通过「节点历史」查看和导出，普通用户和仅限节点的管理员无法查看。暂时移出某个站点的管理范围不等于删除节点。重新接入必须使用新登记编号及新 UUID。迁移脚本 `scripts/merge_nodes.py` 的独立库映射条目使用 `node_uuid` 标记已核实的来源，不接受仅依赖显示名称的旧映射。

## 上线后的地址与密钥变更

接收端使用与 Portal 同版的完整 `edge/` 目录。安装器会在 `/etc/cube-edge/<实例 ID>/app-path` 保存接入目录的绝对路径，并安装 `site_keys.py`。保留接入目录的 `access.json`、`site`、`receiver.json` 和凭据文件，目录仅限 root 写入。每个实例单独建目录和 Compose 项目。已有实例升级时，重新执行本文的 install-receiver 步骤并更新 Nginx 的 module 配置后重载，异机还需重新安装 [Portal 的受限 SSH 接收程序](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md)。

1. 先让应用进入维护并等待策略生效。轮换会重建业务 Web 容器，提前通知使用者。
2. 在应用管理中点击“轮换接入密钥”。管理端根据实例 ID 分发 OIDC、推送、统一退出和身份关联密钥，台账另有摘要密钥。若显示同步中，检查 `cube-policy`、`cube-cert@*` 和接收端日志。请勿用旧接入配置覆盖更新后的文件。
3. 核对业务域名、反向代理、OIDC 回调及接收端，异机使用稳定的内网域名。仅更新域名解析时无需轮换。
4. 启用并等待生效，用新浏览器会话从门户访问服务，检查已有业务数据及统一退出。

参考部署将 cluster、unified 和接入目录置于同一父目录。接入密钥与节点采集口令分开管理。轮换采集口令后检查最新快照及入库时间。

管理节点域名变化时，CUBE_ISSUER 必须更新为当前 OIDC 发行者，浏览器跳转使用的内网域名和后缀也需同步。仅同一身份目录、同一实例迁址时将 `cube.account_namespace` 设为第一次部署的完整 issuer，以保持账号关联。新装留空。该配置不改变令牌的签发者校验，不可用于跨目录合并账号。

## 异机数据库证书

完成数据库实例绑定后，按 [Portal 部署指南](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md#异机-usage-mysql-证书验收) 在管理机登记受限 SSH 通道。已有站点须同步升级两端，确认 W 已安装 python3-cryptography、最新 install-receiver 和 install-web-trust 对应的接收程序。保持 cluster/.env 中的 ADM_DB_DATA 与运行中容器实际挂载一致，单独备份 ADM_ETC 下的实例密钥。无需向 M 开放 MySQL 端口。

在门户 **授权管理 → 证书管理** 核对台账 UUID 和三张证书。轮换前备份数据库及证书，完成后检查回执、报表及最新采样。详见[轮换和恢复](https://github.com/adm-cube-infra/Docs/blob/main/superadmin-guide/certificates.md#异机-usage)。

## 异机采集维护

台账主机 W 使用[门户受限 SSH 通道](https://github.com/adm-cube-infra/Portal/blob/main/Deploy.md#手动接入异机-usage-的采集凭据与来源地址)接收维护操作。更新 W 上的 Portal 接收端 `site_keys.py` 与本仓库的 `cluster/scripts/node_lifecycle.py`，确认管理机 M 已登记 W 并固定其 SSH 主机密钥。台账清单、数据库和门户必须指向同一节点 UUID。每条采集链路只写入其对应站点。一个节点可向多个实例分别上报。不要在 M 重复创建 W 已接管的采集账号。

节点进入维护并在门户轮换凭据时，W 会更新相应转发公钥、采集密码和 MySQL 采集账号。待门户确认后再检查新采样。计算节点换 IP 时，管理机核验主机身份后通知 W 更新 `cluster/applications.json` 和 `/home/usageN/.ssh/authorized_keys` 的 `from=`。核对范围只包含新来源，保留原命令和端口限制。若操作中断，保留 W 的 `cN/secrets/writer-change.json`，恢复连通后从门户重试。脱离和归档仍通过原有站点通道执行。

### Compute 账号范围

在接入 Compute 的节点，`accounting-collector.service` 读取 `/etc/adm-accounting/collector.env`。首次安装的命令已写入 `ADM_COMPUTE_POLICY=1`。升级时先完成数据库迁移并更新 Web，再更新各节点的采集程序。核对 `ADM_NODE_UUID` 与 `/etc/cube-node-uuid` 一致，本地策略副本已生效，再在原环境文件中设置该变量。保留原有节点和端口设置，避免重复定义。

```bash
test -s /var/lib/cube-replica/active/policy &&
grep -Fx "ADM_NODE_UUID=$(cat /etc/cube-node-uuid)" /etc/adm-accounting/collector.env &&
grep -Fx 'ADM_COMPUTE_POLICY=1' /etc/adm-accounting/collector.env &&
systemctl restart accounting-collector &&
systemctl is-active accounting-collector
```

用两个测试成员核对最新快照，分别授予和撤销该节点的 SSH 权限。等采集器刷新后检查记录变化，并确认本地独立用户仍被统计。

采集器约每 10 秒刷新一次身份。从本机 Compute 副本读取节点 UUID、账号启用状态和该节点的 SSH 授权，按 NSS 实际 UID 统计已关联账号。保留本地独立登录账号，跳过锁定占位账号和同机部署的台账专用转发账号。禁用、归档或撤销该节点 SSH 后停止常规统计，已发现的残留任务在退出前仍计入实际用量。历史数据保留。很短的任务可能落在两次扫描之间。

若本地副本缺失或校验失败，采集器写入警告并仅保留本地账号和已识别任务，副本恢复后自动恢复筛选。无需在线查询 IAM。没有启用该环境变量的独立采集器沿用原选择规则。

### 原生 SSH 账号自动关联

先升级 Usage 服务端和数据库，再升级各节点的采集器。已有 UUID 的站点先备份，在维护窗口停止采集器与 Web，在更新后的集群目录按原部署环境运行 `python3 scripts/cluster_schema.py`。该脚本新增 `node_native_identity` 表、按节点隔离的写入视图及对应权限。启动新版 Web 和采集器后核对本地队列、登录和个人报表。旧采集器仍能上传原有数据，无法为新记录提供原生身份凭据。

1. 通过门户创建测试账号，授予某台计算节点的 SSH 和对应 Usage 的访问权，确保该节点在实例管理范围内。登录 SSH 并保持一段时间，等待采集批次入库。
2. 采集器仅在首次发现该 UID 时，从本地生效的 Compute 策略读取 Cube ID 标识。必须满足节点 UUID 一致、账号已启用、有该节点 SSH 权限、NSS 账号与目录 UID、GID、主目录一致且没有本地或迁入绑定冲突。独立账号、历史记录和待核对记录不按同名、同 UID 自动认领。
3. 用同一 Cube ID 登录 Usage 打开工作台。若登录早于采集入库，入库后重新打开工作台或进入门户「关联与用量」。Usage 在实例当前节点范围内按节点 UUID 和 Cube ID 核对记录，事务内写入归属与本人查询授权。旧记录、已有归属、同一节点存在多段 UID 历史等情况留给人工核对。
4. 在门户身份关联中确认「已共享」。停止共享后重新登录，验证查询权不会自动恢复。已经确认的归属仍然保留。此功能不授予 SSH 权限，也不改变任何独立账号的登录方式。

### 手动补关联个人用量

1. 新用户先用 Cube ID 登录目标 Usage 一次。需要保留独立台账账号时，在首次统一登录前先由 IAM 超级管理员处理「台账账号」关联，再核对节点记录。
2. IAM 超级管理员进入门户「授权管理 → 身份关联」，选定目标 Cube ID。在右侧下拉列表中选择目标 Usage 实例下的「节点名记录」。每个节点分别办理。
3. 搜索节点上的 Linux 用户名或 UID。核对节点、登录名、UID、记录编号和时间范围。重装、改名或 UID 复用可能产生多个片段，逐条核实。没有记录时先检查实例管理范围、节点启用状态、采集与入库。
4. 点击「关联」，确认预览中的用户、实例、节点与记录。输入目标 Cube ID 用户名，点击「关联」。此操作会把整条历史记录归给该用户并开放查询。停止共享仍保留历史归属。
5. 在「个人中心 → 关联与用量」刷新，核对近七天汇总。全局管理员、节点管理员的报表可见范围与本人用量归属分开判断。已授权查看他人记录的用户也不会把这些记录计入本人汇总。
