# EvalAgent release 可选隔离运维层（A 统一布局）

`release/` 是 **A 统一仓库内的可选隔离运维层**，不是独立发布包，也不是新的默认启动路径。它只负责一件事：在 `release/runtime/`（或显式 `--runtime`）里管理 A 根 `formal_server.py` 的认证服务生命周期、健康检查、一致性备份与恢复。A 的默认入口 `serve_agent.py`、`formal_server.py` 及其参数保持原样。

> 本文档替代旧 B 发布包模板。旧包的四目录结构、随包探针/依赖副本、独立发布 ZIP、构建清单与 W5 夹具验收均不再适用；本层也不宣称 G5/G7 或新机验收通过。

## 1. 文件与 A 根路径

| release 文件 | 作用 | 依赖的 A 根路径 |
|---|---|---|
| `release/control.py` | 运维控制器：`init/start/stop/health/backup/restore/repair-snapshot/init-accounts/doctor` | `formal_server.py`、`src/openkb_eval`、`data/wiki_e2e/agent.wiki.yaml`、`results/` |
| `release/wrappers/*.ps1` | 一键入口（UTF-8 BOM）；统一用 `-Root` 指定 A 仓库根，默认从脚本位置上两级推导 | 同上；`scripts/`、`pyproject.toml`、`requirements.txt`、`scripts/integration/install_b_assets.py` |
| `release/acceptance.py` | **已退役**的旧 W5 验收驱动；明确拒绝（退出 2），不启动服务/不写证据 | — |
| `release/verify_evidence.py` | **已退役**的旧发布 ZIP 证据核验器；明确拒绝（退出 2） | — |
| `release/requirements-release.txt` | 兼容入口，仅转发 `-r ../requirements.txt`；完整依赖以 A 根 `pyproject.toml` 为准 | `requirements.txt` |
| `release/templates/*.md` | 本层说明：账号、备份恢复、数据/资产、运维 | — |
| `release/MANIFEST.md` | 本层文件清单与支持/不支持边界 | — |

A 根关键路径：`formal_server.py`（认证正式入口）、`serve_agent.py`（本地演示入口）、`scripts/start_agent.ps1`（A 主启动入口）、`scripts/start_services.ps1`（探针 8120 / 指标 8782 / 目录 8790 三服务）、`scripts/integration/install_b_assets.py`（17 项语料/模型资产安装与核验）、`config/agent.yaml`、`data/wiki_e2e/agent.wiki.yaml`、`config/retest.wiki.json`（存在时默认恢复复测配置）、`results/`、`.venv/`。

## 2. 安装（A pyproject + 资产）

在 A 仓库根执行（脚本可从任意 cwd 调用；`-Root` 可显式指定 A 仓库根）：

```powershell
.\release\wrappers\install.ps1
# 若 kb/ 与 models/ 资产尚未安装，提供 B adapters 源目录，按清单校验 17 项哈希后复制：
.\release\wrappers\install.ps1 -AssetsSource '<B adapters 目录>'
# 需要真实探针链路（LlamaIndex / sentence-transformers）时追加 pyproject 可选依赖：
.\release\wrappers\install.ps1 -WithServices -AssetsSource '<B adapters 目录>'
```

- 创建/复用仓库根 `.venv`，执行 `pip install -e <A 根>`（读取 `pyproject.toml`）；`-WithServices` 追加 `[llama,sut]`。
- 资产安装调用 A 的 `scripts/integration/install_b_assets.py --apply`；不带 `-AssetsSource` 时只检查 `kb/wiki_zh/{chunks.jsonl,vectors.npy}`、`models/bge-base-zh-v1.5/` 与 QA-D3 回放题集是否存在，缺失则非零退出（fail-closed）。
- 仅核验资产哈希：`.\release\wrappers\install.ps1 -CheckAssetsOnly -AssetsSource '<B adapters 目录>'`。

## 3. 初始化与启动（默认 formal profile，fail-closed）

```powershell
# 只做静态检查：A 布局、venv/解释器、模块来源、资产
.\release\wrappers\init_runtime.ps1 -DryRun
.\release\wrappers\init_runtime.ps1        # 默认 formal：空业务库、随机账号、校准目标；不 seed 任何提案/证据
.\release\wrappers\start.ps1 -DryRun       # 只打印将启动的 A formal_server.py 命令，不启动进程
.\release\wrappers\start.ps1               # 启动 A 根 formal_server.py --profile formal --config data/wiki_e2e/agent.wiki.yaml
.\release\wrappers\healthcheck.ps1
.\release\wrappers\stop.ps1
```

- `init` 默认自动分配空闲回环端口并写入 `release/runtime/config.json`；可用 `-FormalPort` 固定端口。`-AcceptanceMode isolated`（旧 W5 夹具）会被明确拒绝且不写任何文件。
- `start` 默认传递 `--profile formal`。A 的 `formal_server.py` 会校验真实配置/令牌/探针/指标/LLM/judge_consumer；缺项时进程拒绝启动并输出 `FORMAL_CAPABILITIES_NOT_READY`，`control.py` 报告 `START_FAILED`，不会降级成 mock 或伪成功。
- 仅本地认证冒烟可显式 `.\release\wrappers\start.ps1 -Profile isolated`：仍使用服务端账号、空库与真实 `formal_server.py`，但 `live_ready` 可能为 false，不代表真实 live 能力或验收通过。
- 本地 A 演示（`X-Demo-User`，仅环回）走 `.\release\wrappers\start.ps1 -Mode demo`，委托 A 主入口 `scripts/start_agent.ps1`；该模式为前台演示进程，不归本层 stop/health/backup 管理。
- A 的探针/指标/目录三服务由 A 的 `scripts/start_services.ps1` 独立启动（需要资产与 `.env` 令牌）；本层只管理 `formal_server.py`，不复制、不隐藏、不接管这三服务。

## 4. 备份、恢复与受控快照

```powershell
.\release\wrappers\backup.ps1 -Output 'D:\protected-backups\release-runtime.zip'
.\release\wrappers\restore.ps1 -Backup 'D:\protected-backups\release-runtime.zip' -Target 'D:\restored-release'
```

备份 schema 为 `evalagent-release-backup/v3`（A 布局专用）。备份含运行凭据，按受控敏感文件保管；不放入 `release/`、日志或证据目录。异目录恢复先完整校验再原子启用。详见 `docs/BACKUP_RESTORE.md`。

## 5. 明确不支持（显式拒绝，不静默 mock）

- 旧 W5 干净发布包验收 / 随包夹具（`run_acceptance.ps1`、`acceptance.py`）：退出 2 并说明；不再启动服务或生成通过证据。
- 旧发布 ZIP 的构建清单/证据核验（`verify_evidence.py --release-zip ...`）：退出 2 并说明。
- 旧 B 布局备份（v1/v2）恢复到 A runtime：`LEGACY_BACKUP_LAYOUT_UNSUPPORTED`。
- 把 A 仓库级目标文件（如 `results/wiki_retrieval_config.json`）搬进 runtime 备份：不搬移；`http` 恢复复测配置只重定位到当前 A 根，相关目标文件由 A 侧状态/版本管理负责。
- 真实新机 G7、真实 LLM/Probe/Metric 端到端与自动恢复复测：本轮不执行、不声称通过；需在受控环境按 A 的正式配置验收。

## 6. 验证

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) 'src')
.\.venv\Scripts\python.exe -B -m pytest tests/unit/evolve/test_release_unified_layout.py -q
.\.venv\Scripts\python.exe -B release\control.py doctor --root .
```
