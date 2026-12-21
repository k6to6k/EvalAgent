# release/ 可选隔离运维层清单（A 统一布局）

本目录随 A 统一仓库一起工作，**不是独立发布包**；不修改 A 默认入口与默认端口。所有脚本以 A 仓库根为唯一代码根（`--root` / `-Root`；默认从脚本位置推导）。默认运行目录为 `release/runtime`（已被 `release/.gitignore` 忽略，不随仓库提交）。

| 文件 | 说明 | 关键 A 根依赖 |
|---|---|---|
| `control.py` | 运维控制器：`init`（空 formal 库、不 seed）、`start`（A `formal_server.py`）、`stop`、`health`、`backup` v3、`restore`、`repair-snapshot`、`init-accounts`、`doctor` | `formal_server.py`、`src/openkb_eval`、`data/wiki_e2e/agent.wiki.yaml`、`scripts/start_agent.ps1`、`scripts/start_services.ps1`、`scripts/integration/install_b_assets.py`、`requirements.txt`、`pyproject.toml`、`results/` |
| `acceptance.py` | 旧 W5 验收驱动已退役；显式拒绝（退出 2），不启动服务、不写证据 | — |
| `verify_evidence.py` | 旧发布 ZIP 证据核验已退役；显式拒绝（退出 2） | — |
| `wrappers/install.ps1` | 创建/复用 `.venv`，`pip install -e <A 根>`（可选 `[llama,sut]`），调用 A 资产安装脚本 | `pyproject.toml`、`scripts/integration/install_b_assets.py`、`b_assets_manifest.json` |
| `wrappers/init_runtime.ps1` | 初始化 runtime（默认 formal 空库）；`-DryRun` 仅计划 | `control.py`、`data/wiki_e2e/agent.wiki.yaml` |
| `wrappers/start.ps1` | 默认 `-Mode formal` → `control.py start`（A `formal_server.py --profile formal`）；`-Mode demo` → A `scripts/start_agent.ps1`；`-DryRun` 仅打印命令 | `formal_server.py`、`scripts/start_agent.ps1` |
| `wrappers/stop.ps1` / `healthcheck.ps1` | 仅管理本 layer runtime 的 formal 进程与健康 | `control.py` |
| `wrappers/backup.ps1` / `restore.ps1` | v3 一致性备份与异目录预检恢复 | `control.py`、`src/openkb_eval` |
| `wrappers/init_accounts.ps1` | 生成 QA1/Ops1 服务端账号（不打印密码） | `control.py` |
| `wrappers/run_acceptance.ps1` | 旧 W5 验收入口；把显式拒绝传递给 `acceptance.py`，不启动服务 | `acceptance.py` |
| `requirements-release.txt` | 兼容入口：`-r ../requirements.txt`；完整依赖以 A 根 `pyproject.toml` 为准 | `requirements.txt` |
| `templates/*.md` | README/运维/账号/备份恢复/数据资产说明（A 统一布局） | — |
| `.gitignore` | 忽略 `runtime/` 与缓存，避免凭据入库 | — |

## 支持

- A 布局检查：`python -B release/control.py doctor --root <A 根>`（venv/解释器、模块来源、资产）。
- 空 formal runtime 初始化、`start --dry-run`、默认 formal profile fail-closed 启动、停止、健康、v3 备份/恢复、受控快照修复、账号重生成。
- 静态/离线验证：`tests/unit/evolve/test_release_unified_layout.py`（不启动服务、不访问网络）。

## 明确不支持（不静默 mock）

- 旧 W5/S4 夹具 seed 与 `run_acceptance` 干净发布包验收（退出 2）。
- 旧发布 ZIP 的 `verify_evidence` 核验（退出 2）。
- 旧 B 结构备份（v1/v2）恢复（`LEGACY_BACKUP_LAYOUT_UNSUPPORTED`）。
- 把 A 仓库级目标文件搬入 runtime 备份；`http` 复测目标文件由 A 仓库自身管理。
- A 的探针/指标/目录三服务托管（由 `scripts/start_services.ps1` 独立管理）。
- 真实新机 G7、真实 LLM/Probe/Metric 端到端与自动恢复复测（本轮未执行、不宣称通过）。
