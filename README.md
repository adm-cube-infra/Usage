# Usage · ADM 资源台账

Usage 采集 Linux 宿主机和用户的 CPU、内存、GPU 与登录数据。Web 提供实时监控、历史趋势和资源台账，支持 CSV 与 XLSX 导出。采集器运行在宿主机上。MySQL 和 Web 由 Docker Compose 管理。

## 获取与部署

```bash
git clone --branch main https://github.com/adm-cube-infra/Usage.git
cd Usage
```

- [通用部署与维护](docs/部署指南.md) 介绍数据库初始化、采集器、HTTPS 和备份。
- [指标和数据契约](docs/数据契约.md) 说明指标单位、用户归属和采集覆盖率。
- [架构决策和依赖来源](docs/架构决策.md) 介绍运行组件及采集接口。

## 本地检查

在 Python 3.13 虚拟环境中安装依赖并执行测试。

```bash
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -c requirements-constraints.txt -r requirements-collector.txt -r requirements-web.txt
python -m unittest discover -s tests -v
for script in scripts/*.sh; do bash -n "$script" || exit; done
node --check adm_accounting/static/monitor.js
```
