# 运维说明（A 统一布局 · 可选隔离运维层）

## 1. 作用范围

- 本层只管理 `runtime/` 内的 **A 根 `formal_server.py`**（默认 `--profile formal`，服务端账号认证、HttpOnly 会话、能力预检、审批/撤销/恢复治理）。
- A 的默认入口不变：`serve_agent.py`（本地演示，8001）、`formal_server.py`（默认 8122、默认 isolated）、`scripts/start_agent.ps1`、`scripts/start_services.ps1`。
- **不管理** A 的探针（默认 8120）/指标（8782）/目录（8790）三服务；它们由 `scripts/start_services.ps1` 独立启动并写 `results/` 日志。正式 profile 需要它们和真实配置/令牌/LLM/judge_consumer；本层不会把 fake 值注入环境来制造 `live_ready=true`。

## 2. 运行目录（默认 `release/runtime/`，已被 `release/.gitignore` 忽略）

| 路径 | 说明 |
|---|---|
| `config.json` | `evalagent-release-runtime/v2`：A 根、runtime、host/端口、profile、db/accounts/calibration、agent_config、target_id、retest_config、judge_consumer_url、entrypoints |
| `accounts.json` | 服务端账号（`QA1` quality / `Ops1` ops）；随机生成，仅 runtime 保存，不打印 |
| `calibration.json` | 可逆裁判校准目标（初始 v1/p1；真实执行器写入）与 `*.operations.sqlite3`（存在时） |
| `formal.sqlite` + `formal.sqlite.evidence/` | 空 formal 业务库与受控证据目录；normal init 不 seed 提案/事件/证据 |
| `retests/`（按需） | 真实恢复复测产物（`report_store_runner` 时含 ledger/输出；`http` 时状态主要在主库事件中） |
| `logs/formal.log`、`pids.json`、`last_start.json`、`last_stop_*.json` | 本地日志、PID 与启停记录；不进入备份 |
| `recovery_manual_actions.json`（按需） | 受控快照修复审计；若存在则随备份保留 |

旧 B 发布包的 `runtime` 结构不同；本层只接受自己初始化的 runtime（`schema=evalagent-release-runtime/v2`, `layout=a-unified`），否则明确拒绝。

## 3. 启停与健康

```powershell
.\release\wrappers\init_runtime.ps1 -DryRun
.\release\wrappers\init_runtime.ps1
.\release\wrappers\start.ps1 -DryRun
.\release\wrappers\start.ps1
.\release\wrappers\healthcheck.ps1
.\release\wrappers\stop.ps1
.\release\wrappers\stop.ps1 -Force
```

- 所有 wrapper 统一支持 `-Root <A 仓库根>`、`-Python <解释器>`（默认优先 `.venv\Scripts\python.exe`，其次 `$env:PYTHON`，最后 `python`）；路径全部相对 A 仓库根，不依赖当前 cwd 或 `PYTHONPATH`。
- `start.ps1` 默认 `-Mode formal`：调用 `control.py start` → `python -B <root>\formal_server.py --profile formal --config <agent_config> ...`，cwd 为 A 仓库根，`PYTHONPATH=<root>\src`，并读取 A 根 `.env`（仅填充缺失环境变量；显式环境变量优先）。
- 正式 profile 若缺资产（`kb/`、`models/`、QA-D3）或 `formal_server.py` 能力预检不通过，启动非零失败；日志尾部写入结果，不报告 `RUNNING`。
- `healthcheck.ps1`：HTTP 200 + PID 存活 + （formal profile 时）`live_ready=true` 才返回 `HEALTHY` 退出 0。`isolated` 只代表本地认证服务可达。
- `stop.ps1` 只停止 `pids.json` 中记录的 formal PID：先发 `CTRL_BREAK`（最多 12s），超时回退 `taskkill /T /F`；`-Force` 直接强制终止。不改动 A 三服务。
- `start.ps1 -Mode demo`：委托 A `scripts/start_agent.ps1` 启动本地 `X-Demo-User` 演示（仅环回，默认 8001）；前台运行，不写本层 PID，不参与健康/备份，停止用 Ctrl+C。
- `-DryRun` 只做静态校验/打印命令，不启动进程、不写 PID、不访问网络。

## 4. 真实五阶段 / 探针链路

1. 按 A 文档配置 A 根 `.env`（`OPENKB_EVALAGENT_LLM_API_KEY`、`OPENKB_EVALAGENT_PROBE_TOKEN`、`OPENKB_EVALAGENT_METRIC_TOKEN` 等；模板见 `.env.example`，不入库）。
2. 运行 A 的 `scripts/start_services.ps1` 启动探针/指标/目录（需要 `kb/`、`models/` 与可选依赖 `[llama,sut]`）。
3. 准备真实 `agent_config`（默认 `data/wiki_e2e/agent.wiki.yaml`；formal profile 还要求非示例规则、真实历史库/锚点、可达的 judge_consumer 等）与真实指标环境。
4. `init_runtime.ps1` 后 `start.ps1`；若能力缺失，`formal_server.py` 明确报告 `FORMAL_CAPABILITIES_NOT_READY`，本层如实失败。真实 LLM/指标外呼与 G7 不在本轮声明范围。

## 5. 故障排查

- 启动失败：看 `release/runtime/logs/formal.log` 与命令输出中的 `formal_log_tail`；确认资产、`.env`、agent_config、judge_consumer 与端口。
- `RUNTIME_NON_EMPTY`：换 runtime 或显式 `--fresh`（只清理本层可识别 runtime 或 `release/` 下目录）。
- `A_LAYOUT_INCOMPLETE`：`--root` 未指向含 `formal_server.py`、`scripts/`、`src/`、`data/wiki_e2e/` 的 A 整合仓库根。
- 401/403：账号来自服务端 `accounts.json`；演示头 `X-Demo-User` 不授予正式服务权限；重启后内存会话失效需重新登录。
- 备份 `BACKUP_BUSY`（75）：有写入/备份持有 runtime 互斥量，稍后重试；不会生成半成品 zip。
- 恢复失败：目标非空或校验失败；暂存区会清理，不污染已有目录。

## 6. 备份/恢复与账号

见 `docs/BACKUP_RESTORE.md`、`docs/ACCOUNTS.md`。备份含运行凭据，按受控敏感文件保管。
