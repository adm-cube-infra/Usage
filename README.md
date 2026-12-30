# Cube Usage

[手动部署](Deploy.md) · [平台文档](https://github.com/adm-cube-infra/Docs)

[GHCR 预构建镜像](Deploy.md#使用-ghcr-预构建镜像) 支持 Linux AMD64 和 ARM64，保留源码构建流程。

Cube 接入支持按实例轮换凭据。使用固定的业务域名，轮换不改变实例 UUID。旧集群升级必须先核对节点映射、站点身份和原采集器队列。详见[部署和维护指南](Deploy.md)。

[Cube 部署指南](Deploy.md) · 统一认证使用 `cube-main` 分支。[独立版](https://github.com/adm-cube-infra/Usage/tree/main) 单独维护。

## Cube 版本说明

成员通过 Cube ID 登录后，可以在同一工作台切换计算节点、查看个人用量并导出报表。节点管理员按获授权的范围查看统计，全局管理员可以跨节点汇总。

不同节点上的 Linux 用户名和 UID 可以不同。[Cube Portal](https://github.com/adm-cube-infra/Portal) 维护身份关联，Usage 按节点和账号归集历史用量。新增节点时，还需在目标机器上部署[采集器](adm_accounting/collector.py)。

## 节点范围与历史归属

新建的原生 Cube ID SSH 账号在首次采集并确认身份后，可自动关联本人的台账记录。迁入账号、旧记录和归属不明确的记录仍需人工确认。停止共享后不会自动恢复。详见[自动关联和手动补关联](Deploy.md#原生-ssh-账号自动关联)。

台账按计算节点 UUID 隔离采集数据，自动核对数据库与站点身份。全局管理员可以通过「节点历史」查询和导出已移除节点的记录。台账可以先空载启动。超级管理员在 Portal 为每个实例选择指定计算节点，也可以自动纳入后续接入的计算节点。实际采集还需要配置数据库节点、转发链路并在目标机部署采集器。

缩小范围后，对应节点的单独管理规则和记录共享会被清除，采样历史仍保留。再次纳入时应重新核对单独授权和共享。全局管理员覆盖实例当前范围内的节点。

同一节点更换登录名后，历史记录可能按身份分段。按记录编号、原名、UID 和时间段核实归属，分别确认共享。已有部署按指南应用 [004_cube_scope.sql](db/migrations/004_cube_scope.sql)。

Web 与计算节点可以分别使用 AMD64 和 ARM64。按目标架构准备[离线依赖](Deploy.md#amd64-和-arm64-离线依赖)，同一台账可汇总两种架构的采集数据。

## 组件概览

按节点和用户统计 CPU、内存与 GPU 使用量，提供实时监控、历史报表和导出。采集器部署在计算节点，Web 与 MySQL 集中部署。

[数据契约](docs/数据契约.md)说明采样口径。首次初始化后请在开放网络访问前运行 `python -m adm_accounting.manage reset-password` 修改本地管理员初始密码。

## 本地检查

在 Python 虚拟环境中安装两组依赖后执行：

```bash
python -m pip install -c requirements-constraints.txt -r requirements-collector.txt -r requirements-web.txt
python -m unittest discover -s tests -v
python -m compileall -q adm_accounting
bash -n scripts/*.sh
node --check adm_accounting/static/monitor.js
```

`compose.yaml` 定义独立的 MySQL 和 Web 容器。Web 容器统一提供门户、台账和实时监控。`deploy/systemd/` 管理宿主机采集，`db/migrations/` 管理追加式 Schema 迁移。运行文件和真实凭据由宿主机生成和维护。Chart.js、Flatpickr 及其 MIT 许可证位于 `adm_accounting/static/vendor/`。

## 部署配置

使用 Python 3.11 或更高版本和 PyYAML 6。首次配置时在当前仓库运行以下命令。

```sh
python3 -m pip install 'PyYAML>=6,<7'
install -m 600 config.example.yaml config.yaml
```

编辑 [示例](config.example.yaml) 的本地副本 `config.yaml`，然后执行以下检查和生成命令。

```sh
python3 configure.py --check
python3 configure.py
python3 -m unittest test_config
```

配置必须保留示例中的字段。重复键、未知键和非法端口会导致检查失败。生成器读取当前仓库的模板，输出到全新的 `build/`。后续发布可用 `--config 文件路径 --output 新目录`。输出包含部署所需的文件，生成操作不会安装软件、改动在线服务或覆盖旧目录。请使用生成目录中的配置和代码部署。带有密钥的输出目录仅限管理员读取，禁止提交到 Git。

### 台账部署

每个 Usage 实例在 Portal 独立登记。将接入配置中的 `client_id` 同时填入 `cube.client` 和 `cube.issuer_slug`，分别保存客户端密钥和 `summary_token`。内网反向代理应允许门户通过 HTTPS 访问 `/internal/personal-usage`，公网关闭该路径。独立安装脚本可通过 `ADM_CHECK_SITES` 指定要额外检查的站点，多个域名用空格分隔。

在生成目录中用 `docker compose config --quiet` 检查 Compose 合并结果。配置使用 `.env` 和 `variables.env`。启用 Cube ID 时会自动加载 `compose.cube.yaml`。将生成的 `secrets/oidc` 和 `secrets/iam-summary` 安装到 `web.etc/secrets/`。空路径表示目标端已提供该凭据。数据库、CSRF 和各角色随机凭据仍由初始化脚本创建。

采集端使用 `collector.env` 和 `deploy/collector.toml`。通过 SSH 转发时，`collector.local_port` 是本机端口，`database.port` 是管理节点的转发目标。保留现有数据卷时，请使用原来的项目名和数据库路径。旧双机独立部署的辅助脚本仅用于历史安装，不参与集中式 Compose 启动。

## 集成环境

部署前请替换示例地址、域名和节点配置，单独提供密钥、证书与环境变量。跨服务安装脚本和现场运维资料由部署环境单独管理。

相关组件包括 [Portal](https://github.com/adm-cube-infra/Portal)、[SSO](https://github.com/adm-cube-infra/SSO)、[Compute](https://github.com/adm-cube-infra/Compute)。
