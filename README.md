# Usage · ADM 资源台账

## 独立版说明

管理员可以在同一个 Web 入口查看服务器当前负载、追踪历史趋势，并按用户和设备导出资源台账。每台 Linux 服务器独立运行采集器、Web 和 MySQL，使用本地管理员账号登录，无需部署 Cube ID。

| 分支 | 适用场景 | 登录与统计范围 |
| --- | --- | --- |
| `main`（当前分支） | 按服务器独立部署 | 管理员登录本站，查看本机 Linux 用户和设备的用量 |
| [`cube-main`](https://github.com/adm-cube-infra/Usage/tree/cube-main) | 接入 Cube ID，集中管理多台计算节点 | 成员查看个人用量，管理员按授权范围查看节点或集群统计 |

例如，两台服务器分别部署独立版后，各自保存本站历史。同一成员在两台服务器上的用量需要分别查询。若要把不同节点上的用户名和 UID 关联到同一成员并汇总用量，请选用 `cube-main`。

## 组件概览

| 组件 | 作用 |
| --- | --- |
| [宿主机采集器](adm_accounting/collector.py) | 由 systemd 管理，读取 cgroup v2、登录会话和 GPU 指标，生成实时快照并按时间段汇总用量 |
| [实时监控](adm_accounting/templates/monitor.html) | 查看整机负载、用户占用、GPU 设备和进程，回看历史趋势，检查数据库和待写入队列状态 |
| [资源台账](adm_accounting/templates/report.html) | 按日期、时段、用户、设备和指标筛选，预览结果并导出 CSV 或 XLSX |
| [Web 与 MySQL](compose.yaml) | Docker Compose 管理两个容器。Web 提供登录、监控和报表，MySQL 保存历史数据 |

实时监控读取最近的采集快照，历史查询读取 MySQL。数据库短时不可用时，采集器将待写入的批次保存在本地 SQLite 队列中，恢复后补写。

### 如何读懂用量

- **采集覆盖率**反映所选时段内有多少时间取得了有效数据。查询 10 小时、有效观测 8 小时，覆盖率就是 80%。已观测到的零用量计入覆盖，缺失时段不会按零用量补齐。
- **GPU 平均占用**按设备累计。同一用户在有效观测时段内全程占用两张卡，汇总可达 200%。判断计算活跃程度时应另看 SM 利用率，无法可靠归属的数据记为 `N/A`。

更多指标单位、用户归属和统计示例见[数据契约](docs/数据契约.md)。

## 获取与部署

在使用 systemd 和 cgroup v2 的 Linux 宿主机上准备 Python 3.13、Docker Compose 和 Nginx。以下命令以 root 身份执行，与[部署指南](docs/部署指南.md)使用相同的安装路径，适用于首次安装。

```bash
git clone --branch main https://github.com/adm-cube-infra/Usage.git /opt/adm-accounting/current
cd /opt/adm-accounting/current
```

从部署指南的[准备配置](docs/部署指南.md#准备配置)继续，跳过已执行的克隆和切换目录命令。

1. 复制[运行环境示例](deploy/compose.env.example)和[采集配置](deploy/collector.toml)，为本机设置站点域名、服务器标识、时区、数据目录和采集范围，生成独立凭据。
2. [初始化数据库和 Web](docs/部署指南.md#初始化数据库和-web)。首次启动 Web 前执行指南中的 `reset-password` 命令设置本地管理员密码。
3. [启动采集器](docs/部署指南.md#启动采集器)。NVIDIA GPU 使用驱动提供的 NVML，沐曦 GPU 需安装相应 SDK 并[构建探针](scripts/build-metax.sh)。
4. [配置 HTTPS 和备份](docs/部署指南.md#配置-https-和备份)。默认 Web 和 MySQL 分别监听本机回环端口 `14883` 和 `14336`，由 Nginx 提供 HTTPS 入口。

登录后，先确认实时监控中的用户和设备信息随采样更新，再选择已完成的时间段查询台账并导出报表。若实时数据正常、历史数据缺失，可先查看采集器日志和待写入队列。

## 本地检查

在仓库根目录运行以下命令。Python 测试使用独立虚拟环境，前端语法检查需要 Node.js。

```bash
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -c requirements-constraints.txt -r requirements-collector.txt -r requirements-web.txt
python -m unittest discover -s tests -v
python -m compileall -q adm_accounting
for script in scripts/*.sh; do bash -n "$script" || exit; done
node --check adm_accounting/static/monitor.js
```

## 相关文档

- [部署指南](docs/部署指南.md)涵盖安装、密码重置、会话撤销、备份和隔离恢复。
- [数据契约](docs/数据契约.md)解释采样间隔、统计口径、覆盖率和用户身份识别。
- [架构决策与依赖来源](docs/架构决策.md)记录组件选型、采集接口和许可证。
