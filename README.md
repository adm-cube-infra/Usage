# Cube Usage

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

## 集成环境

部署前请替换示例地址、域名和节点配置，单独提供密钥、证书与环境变量。跨服务安装脚本和现场运维资料由部署环境单独管理。

相关组件包括 [Portal](https://github.com/adm-cube-infra/Portal)、[SSO](https://github.com/adm-cube-infra/SSO)、[Compute](https://github.com/adm-cube-infra/Compute)。
