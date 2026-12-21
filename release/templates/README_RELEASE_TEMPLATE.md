# EvalAgent 正式发布包 {{RELEASE_ID}}

本包为 EvalAgent 0.2.0 第一批 B 侧独立修复 T1–T9 的候选发布包（仅供 Codex 独立审核，不代表公司验收通过）。前后端、正式管理启动入口、真实指标执行依赖、评测目标探针、自包含 S4 样本/基线、配置模板、部署脚本与证据核验工具均在包内。运行不需要开发仓库、个人目录或预先启动的服务。

## 1. 包内容

| 路径 | 内容 |
|---|---|
| `agent/formal_server.py` | 正式管理服务入口：服务端账号登录/HttpOnly 会话、只读账号、能力预检、双签自动实施、撤销→真实自动复测→恢复归档、异常/恢复审计 |
| `agent/src/openkb_eval/` | EvalAgent 0.2.0 运行库（含 W1–W5 增量） |
| `agent/web/evolution.html` | 同源管理前端：真实登录/当前身份/退出/过期重新登录；只按后端允许动作显示按钮并回读事实、回执、异常处置、恢复归档 |
| `agent/config/` | 指标/规则与 Agent 配置样例 |
| `runtime_deps/openkb-eval-adapters/` | 真实指标 runner（依赖基线 `1fc5981` 的 `metrics_run_adapter.py` 与 `src/openkb_eval`） |
| `services/openkb/` | 真实探针/检索服务源码与配置模板 |
| `data/s4_candidates/` | S4 候选知识库（仅用于隔离验收）、S4-D1 题集、构建时生成的真实 T2 baseline report store 与元数据 |
| `release/control.py` | 运行时控制器（初始化、启动、停止、健康检查、一致性备份 v2、异目录预检恢复、可信快照修复审计、模块来源检查） |
| `release/acceptance.py` | 干净环境真实 HTTP 验收驱动（可选自测） |
| `release/verify_evidence.py` | 从 zip/日志/退出码/数据库派生核验验收证据 |
| `*.ps1` | `install/init_runtime/start/stop/healthcheck/backup/restore/init_accounts/run_acceptance` 运维入口 |
| `requirements-release.txt` | 已锁定的完整 Python 依赖（含传递依赖） |
| `SBOM.cdx.json` | CycloneDX 1.5 软件物料清单 |
| `VERSION.json`、`BUILD_MANIFEST.json`、`SHA256SUMS` | 构建来源、逐文件摘要与校验清单 |

## 2. 环境与安装

- 验证平台：Windows x64、Python 3.14.2（代码要求 Python ≥3.10）、PowerShell 7/Windows PowerShell。
- 首次安装会创建包内 `.venv` 并从 `requirements-release.txt` 安装固定版本依赖；需要可访问配置的 Python 包索引。安装不会使用开发仓库或设置的 `PYTHONPATH`。

```powershell
Set-Location '<解包后的发布目录>'
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
.\install.ps1
.\healthcheck.ps1   # 初始化前应返回非零/未初始化，这是正常状态
```

记录实际导入模块路径（必须指向本发布包及本包 `.venv`，不能指向开发仓库）：

```powershell
.\.venv\Scripts\python.exe -B .\release\control.py doctor --root .
```

## 3. 正式空库初始化与显式隔离回归模式

```powershell
# 默认 formal：只创建空业务库/必要运行配置，不插入验收提案、事件或证据
.\init_runtime.ps1
# 缺少真实配置/服务/执行器时，正常启动明确报告 FORMAL_CAPABILITIES_NOT_READY，不静默降级

# 仅做本地隔离回归时，必须显式选择 isolated（会生成 W5 裁判校准预置单，不是真实五阶段原单）
.\init_runtime.ps1 -AcceptanceMode isolated -Fresh
# 可选固定端口：-ProbePort 19090 -FormalPort 18122
```

初始化只在 `.\runtime\` 写入运行数据：随机生成探针令牌与两个服务端账号密码（不打印、不进入发布包/日志/证据）、准备可逆裁判校准原件、复制本地探针与知识库、写配置模板。**只有 `--acceptance-mode isolated` 才创建 PENDING 验收夹具**；默认 formal 的 `change_request`、草稿与证据均为空。发布包本身不含这些凭据。账号/安全边界见 [docs/ACCOUNTS.md](docs/ACCOUNTS.md)。

## 4. 启动/健康检查/停止

```powershell
.\start.ps1
.\healthcheck.ps1
.\stop.ps1            # 正常关闭（CTRL_BREAK，等待退出）
.\start.ps1
.\stop.ps1 -Force     # 强制终止（taskkill /T /F），用于恢复性测试
```

`start.ps1` 同时启动本地真实 OpenKB Probe（读取包内 S4 知识库）和正式管理服务（挂载同源前端/API）。启动结果、PID、日志位于 `runtime\pids.json`、`runtime\logs\`、`runtime\last_start.json`。正常关闭记录 `runtime\last_stop_graceful.json`，强制关闭记录 `runtime\last_stop_force.json`。

默认配置端口见 `runtime\config.json`；formal 监听 `127.0.0.1`，不应直接暴露公网。生产网络入口、TLS、企业 SSO 与本隔离包的服务端测试账号边界不同，详见 `docs/OPERATIONS.md`。

## 5. 身份、能力预检与事实边界（W7/W8）

- 正式页面只显示登录表单与登录后的服务端身份；已移除演示身份下拉及 `X-Demo-User` 请求头。Cookie 为 HttpOnly/SameSite=Strict，也支持登录返回的短期 Bearer 会话；刷新时 `/auth/me` 校验，退出使服务端 token 失效，过期请求返回 401 并回到登录页。会话 TTL 默认 8 小时，隔离测试可在运行配置设置 `session_ttl_seconds`。
- `/api/v1/change-requests`、审批、撤销、复测等除健康/能力/认证端点外均要求已认证会话；伪造身份头无效。只读账号可查看、不能签批/撤销/复测。
- 首次签批前、API 入口与真正执行前均检查部署的真实执行器能力。当前隔离包仅注册受控 `judge`（裁判校准）执行器；`retrieval_config / candidate_bm25_retrieval / candidate_depth` 原提案因没有绑定真实检索配置消费端与回滚接口，页面显示具体原因，首次签署直接 409 且不写签名/目标。不将阈值目标线、改名或手写载荷当成检索生效。
- 已批准但未确认生效的旧单保留原签名、请求和证据；受支持的单可通过 `POST /api/v1/change-requests/{id}/resume` 安全幂等续办；不支持的保持明确待处置，不重复签署、不伪造 APPLIED。
- `approved` 仅表示签署完成；页面和后端只在真实执行回执确认后显示 `APPLIED`。撤销回执成功、复测进度、`rollback_recovery_archive` 分别显示；恢复归档不是收益归档。
- 健康返回外层 `status=ok`、`profile` 与 `live_ready` 分列；隔离运行 `live_ready=false` 时列出缺项。接口不自动降级到 mock 或正式配置。
- 正式业务模块与发布启动器不读取测试故障开关，正式子进程不继承 `OPENKB_EVAL_FAULT_POINT`；故障中断只在测试侧包装器中调用真实写入/真实 runner 后终止子进程。生产运行互斥量保持在工作代码中。
- 新签在提交数据库前再次核对执行器能力、参数/范围、当前 before 版本、回滚存储、证据和审批身份；第二签同样复核，实际写入前执行端再校验。历史成功回执按原稳定请求号只读核对并补录，不重写目标。

## 6. 干净环境真实 HTTP 与浏览器验收

在完成安装、未初始化（或 `init_runtime.ps1 -AcceptanceMode isolated -Fresh` 后）的干净解包目录执行：

```powershell
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
.\run_acceptance.ps1 -AcceptanceMode isolated -Output '..\isolated_acceptance_evidence'
```

验收驱动只用本包 `.venv`/本包脚本：清除开发 `PYTHONPATH` 子进程环境、记录实际模块来源、启动真实 Probe+正式服务、经真实 HTTP 完成：

1. 两独立账号登录；原 PENDING 提案首签 `pending(1/2)`、二签 `APPLIED`；真实 `JudgeCalibrationExecutor` 将目标校准文件 v1→v2，记录前后版本/回执；
2. 真实 HTTP 撤销，目标恢复 v1；自动调用包内真实 `metrics_run_adapter.py` 对本地真实 Probe/真实 S4 题集重算；产生不同于 baseline 的新 RUN/新批次；`rollback_recovery_archive` 一条归档；原 `evolution_archive` 为 0；
3. 重复撤销/手工复测幂等，不新增实施/撤销/复测/归档；
4. 正常关闭并重启一次；强制终止并重启一次；每轮重启回读同原单、证据、签署、目标版本与归档，计数不变；
5. 在线备份与异目录恢复校验（备份含运行凭据，仅保存在验收临时目录，证据不复制备份内容）；
6. 输出 `evidence.json`、命令记录 `commands.jsonl`、服务/PID/状态快照和日志。

验收输出在包外指定目录。随后用证据派生核验器重新核验 zip 摘要、运行日志、命令/退出码、导入路径、数据库/HTTP 派生场景结果；缺失日志或篡改摘要必须非零：

```powershell
.\.venv\Scripts\python.exe -B .\release\verify_evidence.py `
  --release-zip '<发布 zip 路径>' --evidence '<验收输出>\evidence.json'
```

## 7. 配置模板、数据准备和索引重建

- 配置模板：`services/openkb/config.template.yaml`、`data/s4_candidates/adapter.template.yaml`、`agent/config/agent.example.yaml`、`agent/config/metric_registry.json`、`agent/config/metric_definitions.json`。运行配置由 `init_runtime.ps1` 从模板生成到 `runtime/`；密钥只用环境变量/运行目录文件，模板不含真实凭据。
- 数据准备/替换目标/索引重建：见 [docs/DATA_PREPARATION.md](docs/DATA_PREPARATION.md)。包内 S4 样本仅为隔离验收数据，不得冒充正式生产发布。
- 备份恢复：见 [docs/BACKUP_RESTORE.md](docs/BACKUP_RESTORE.md)。
- 日常启停、健康、日志、故障排查：见 [docs/OPERATIONS.md](docs/OPERATIONS.md)。
- 账号初始化：见 [docs/ACCOUNTS.md](docs/ACCOUNTS.md)。

## 8. 版本、构建来源与校验

- 发布标识：`{{RELEASE_ID}}`；EvalAgent 版本：`0.2.0`。
- Git 基线：分支 `feat/b-side-p0-2-1220`，HEAD `ff8ccb4`，包含开工前累计增量与本轮第一批 T1–T9 修复（未提交/未推送）。
- 依赖基线：`openkb-eval_adapters_1fc5981`（commit `1fc5981`）；包内 `runtime_deps` 为其所需源码/runner/配置快照，不依赖旧工作区。
- `BUILD_MANIFEST.json` 列出每个包内文件的 SHA-256/字节数与构建时 baseline/依赖摘要；`SHA256SUMS` 可离线逐文件校验；发布 zip 的 SHA-256 发布在同级 `.sha256` 文件与 W5 交接清单中。
- `SBOM.cdx.json` 列第三方固定版本与第一方组件；第一方是当前工作区构建，不声称来自已提交 tag。
- 本包内的初始化裁判校准提案用于隔离管理/撤销/复测/归档回归，不包含在线 LLM 调用，不算作自然五阶段新产生的提案、生产数据或历史 RUN。检索原提案的完整闭环与自然产生的可执行原单仍需外部能力/独立验证，未宣称 G5 通过或公司验收通过。
