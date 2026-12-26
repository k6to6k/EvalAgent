# Changelog

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Changed

- 新增可选统一探针协议服务 `openkb-eval.probe_service`（FastAPI + pydantic v2 + 自动 OpenAPI 3 + uvicorn），
  暴露 `/probe/v1/capability|query|retrieve|audit|inject|inject/rollback`；底层复用当前
  `HTTPJSONAdapter` / `ProbeLayer`，不包含旧参考知识库 SUT。`metrics_run_adapter` 支持
  `--adapter probe --base-url http://127.0.0.1:8110` 经该协议调用第三方系统。

- 大模型调用统一为 `deepseek-v4.1-flash`：本机 8090 网关改为转发到 DeepSeek
  API（密钥只保存在本地未跟踪的 `.env`）；OpenKB-Eval 的 LLM 裁判与
  EvalAgent 诊断模型同步切换，WeKnora、FastGPT、AnythingLLM 的模型名与
  AI Proxy channel 同步更新。真实 API Key 存在时仍默认启用语义/安全裁判。
- `/run` 评测运行时的选题下拉改为只提供综合回归题库 `LOCAL-2026`
  （107 题），默认选中它；`HNU-GRAD-mini`、`QA-*`、`SEC-*`、`BUSINESS` 等
  其它题卷不进入运行时下拉，但数据文件、历史 RUN 与 CLI `--qa` 入口保留。
  页面字段名与错误文案同步改为“综合回归题库”。
- 全仓 `ruff` 告警清零（168 → 0）；`.gitlab-ci.yml` 的 lint job 去掉 `allow_failure`，
  CI 从"仅提示"变为阻断门禁。conformance 适配器 target 同时补上 `Path` 导入，
  并修复 `return` 之后的死代码——`remote_capability` 现在真正写入 `target.extra`。
- **知识库迁出本仓**，成为独立服务：`D:/openkb-eval/kb-systems/`。
  `hnu_grad` → `hnu-kb`（http://127.0.0.1:8401），`wiki_zh` → `wiki-kb`（http://127.0.0.1:8402），
  两者独立进程、独立端口、独立 Qdrant 索引与指纹；`demo_mini` 已删除。
  本仓 `kb/` 只留一个挂载点说明，评测框架今后应走 HTTP 接口读库，不再直读文件。
  服务侧用 Qdrant 本地嵌入式索引（`pip install qdrant-client`，无需 Docker），
  外层 FastAPI 暴露 `/health /v1/info /v1/docs /v1/chunks /v1/search`。
  注意：`/ui` 的知识库视图会因 `kb/` 为空而显示空列表，属预期；改建远程读库是下一步。

### Added

- **B 侧波次 3 · AB 联合验证脚本与 `11-P01`/`G3`/`11-P03`/`11-P04` 回归单测（对齐 `origin/main@fce6af5`，2026-12-26）**：
  - 在 `origin/main@fce6af5`（已合入 A 侧 `3aa9d2c` 公司库 `.env` 独占切模型与 `_llm_capability` 模型列表核对、`8d78f59`/`fce6af5` 正式入口 `G3` `target_state`/`evaluation_k` 透传）之上，补充 AB 联合验证脚本 `scripts/verify_ab_11p03_multi_round.py`、`scripts/verify_ab_11p04_dual_model.py` 与联合回归单测 `tests/unit/evolve/test_ab_handoff_p01_g3_p04_alignment.py`。

- **B 侧波次 2 · 方案 A `v5` 原生指纹对齐、归档/观察态显式口径与统一语料评测前核验（2026-12-26）**：
  - `company_shared_sync.py` 自动探测并原生透传 `openkb-eval_20261226_extraction_v5` 的 `sync_report_store_to_agent_shared(..., corpus_fingerprint=...)`（旧包自动回退补写），并新增 `verify_scheme_a_three_files()` 方案 A 三文件完整性与零旧 HNU 泄漏自检；`scripts/assemble_company_shared_db.py` 支持 `--baseline-config`、`--dataset-id`、`--formal-db`；`config/baseline_acceptance.json` 更新当前评测包标识至 `extraction_v5`。
  - `/api/v1/evolution/archive` 在保持 `falsified` 行 `gain_pp=null`/`gain_unit=null` 与全局 `summary` 契约不变的前提下，增量返回 `summary.scope="global_unfiltered"`、`summary.scope_note`、`gain_empty_reason`、`gain_note`；`web/evolution.html` 显式标注 `falsified` 按口径留空、累计收益全局聚合与 `observation` 不出灯；`formal_server.py` 解除 119 题来源硬编码并在 `shared_runs` 中显式标记 `trend` 观测态；新增 `docs/B侧本地联调编号与字段对应核对表.md`。
  - 新增离线 fail-closed 统一语料导入与文档映射评测前核验模块 `src/openkb_eval/evolve/corpus_import_verification.py`、CLI `scripts/verify_corpus_import.py` 及示例模板 `config/corpus_import_manifest.example.json` / `config/kb_import_receipt.example.json`，覆盖 `corpus_sha256`、`S5_ACCEPTED`、gold 覆盖率、多对一碰撞告警、200 题出灯门槛（平滑支持 119 题观察态与 460 题扩展）及跨知识库横向可比核验。

- **B 侧公司库 `8901` 串行 HTTP 执行器与方案 A 共享库同步（2026-12-26）**：新增 `EvalProviderHttpMeasurementProvider`（`config/retest.company_8901.json`）及 `company_shared_sync.py` / `scripts/assemble_company_shared_db.py`，支持 Tailnet 定向代理（回环直连）、串行租约锁、标准化 `report_store.db` 落盘与 `QA-D1.corpus` 指纹回写（仅走基线包 `sync_report_store_to_agent_shared()`）。管理端 `request_meta()` 同时兼容标准 `Idempotency-Key` 与 `X-Idempotency-Key` 请求头；`/api/v1/measurements` 严格将样本不足 200 的上游 `observation` 指标输出为 `status="observation"`、`eligible_by_sample_size=false`、`closeout_eligible=false`、`observation_only=true`、`lamp_eligible=false`，并附带按请求落盘的 `shared_db_sync`；`/api/v1/environment` 新增 `probe_error` / `dataset_error` 诊断字段并修正公司库题库来源文案；`scripts/start_formal.ps1` 支持 `-Mode historical_r5 | company_8901` 双模式。

- **统一前端新增“完整流程”页面（2026-12-20）**：`/ui#flow`（及 `/flow`
  直达路由）把共享 `fg_whitebox` 适配器、T2 formal 结果、shared v1.3 感知输入、
  EvalAgent 五阶段和管理库事件/待审批提案串成一条可读链路；数据全部来自现有
  真实 API，显示 `RUN-20261219-0001`（批次 `889b…`）、loop #2、事件和 pending
  提案。无运行数据时显示明确空态，不构造假数据。
- **FastGPT 规则接管与 Handoff 多轮修复（2026-12-20）**：新增
  `data/fastgpt_e2e/fastgpt_recall_rules.yaml`，按 `config/metric_targets.json`
  的 FastGPT T2 目标线（`recall_in_domain`/`recall_cross_domain` 0.90、
  `recall_multi_hop` 0.50、min_sample_size=200）替换旧的 `wiki_multi_hop_rules.yaml`；
  `config/agent.fastgpt.provider.yaml` 和 `config/agent.fastgpt.yaml` 已切换到该文件。
  修复 Handoff live 路径忽略 `--max-rounds` 的问题。真实运行
  `RUN-FASTGPT-PROVIDER-T2-FASTGPT-002` 终态 `COMPLETED`，事件摘要为
  `FASTGPT-RECALL-*`，写入 loop #4 与 1 条 pending `fastgpt.retrieval` 提案；
  数据来源为 FastGPT 1613 篇语料，旧 WIKI 规则运行只作历史保留。
- **清理旧 WIKI 提案（2026-12-20）**：3 条旧 WIKI 规则变更提案经生命周期驳回并留审计；
  旧的 `wiki-kb / wiki_zh` 内容自进化提案 `ECP-20261217-155631-4CFB15` 移至仓库外归档。
  当前 FastGPT pending 仅 1 条。
- **FastGPT 内容自进化支持（2026-12-20）**：`eval-content` 的 `KbClient` 新增
  FastGPT `/version` + `/chunks` 读取模式（默认 8091，映射 `docKey/chunkKey/title/text`，
  跳过 `__eval_inject__` 注入块；`--kb-protocol auto|fastgpt|kb-systems` 保留旧
  kb-systems `/v1` 兼容）。真实 FastGPT KB 生成内容提案
  `ECP-20261220-112654-6F9726`（来源 `fastgpt`、版本 `ec7d57363c7795cb`、
  1 个候选通过校验），前端“内容自进化”页可读取并展示。
- **评测完成 → 自动真跑 Agent → 自动出提案（2026-12-20）**：在
  `scripts/metrics_run_adapter.py` 写完 report_store 并同步 shared 后，新增
  `evolve/agent_auto.py` 触发链路：仅 T2/T3 formal 且适配器匹配时，从本次评测
  PUBLIC 批次加载 shared，直接使用真实 `HandoffEvolutionRuntime`（FastGPT 共享
  适配器 + Provider Metric/Dataset + 远程 DeepSeek）运行，不经过 demo CLI/Mock。
  默认最多 3 轮，自动状态落 `eval/agent_auto_runs/<评测 RUN>.json`，同一 run
  防重；`OPENKB_EVAL_AGENT_AUTO=0` 可关闭。真实 `RUN-20261220-0002` 自动触发
  `AUTO-RUN-20261220-0002`，`COMPLETED` 并生成 2 条 pending 提案
  `PROP-AUTO-RUN-20261220-0002-01/02`，当前 loop #6 waiting_approval；
  `RUN-20261220-0001` 自动触发 2 轮后归因不足、0 提案，真实记录为
  `INSUFFICIENT_EVIDENCE`（未伪造）。
- **修复 live run → 统一管理库 Handoff 写入链路（2026-12-20）**：
  - `handoff_proposal_store` 的提案证据校验接受 `handoff_evidence` 中的
    `PROBE_RAW` 证据，不再误报“提案引用的行动证据未写入正式表”；
  - 真实 Handoff 运行复用 report-sync 的 `latest-report:<target>/<adapter>`
    规范适配器身份，并兼容 provider `completed` / report 批次 `partial` 的状态；
  - 真实 Handoff 触发批次登记 `management_run_meta`，管理端运行历史可见。
  真实 T2 run `RUN-FASTGPT-PROVIDER-T2-HANDOFF-001` 已完成五阶段并写入
  `eval/agent_management.sqlite3`：run id 41、1 条 event、2 条 pending 提案、
  1 条 waiting_approval loop、24 条 run_log；管理 API 已验证可见。
- 完成 EvalAgent 运行接线：Probe 8120 切换为最新适配器组参考 SUT
  `openkb-facade`，Metric 8782 / Dataset Catalog 8790 由 wiki_zh 联调栈提供，
  验证最新 `evolve` 的真实五阶段调用（旧探针 `RUN-WIKI-LIVE-010` 为 `COMPLETED`，
  最新探针 `RUN-WIKI-LIVE-011` 合法收敛到 `INSUFFICIENT_EVIDENCE`）。
  控制台启动时自动把最新 `eval/report_store.db` 的
  16 个评测批次与 12 份报告同步到 `/api/v1` 管理端（幂等，可用
  `OPENKB_EVAL_AGENT_SYNC=0` 关闭）；迁入旧预览页 `app.py`、独立
  `openkb_eval.agent_cli`/`openkb-eval demo` 命令及 `data/wiki_e2e`、QA-D3 联调数据。
  Agent 的 65 个测试文件、fixtures 与 conftest 已并入当前 `tests/`，与适配器组
  原有测试统一运行：1278 passed，58 skipped。
- EvalAgent 新增评测内容自进化（KB-first）：直接只读 `kb-systems` 最新独立知识库
  HTTP API（wiki-kb 8402 / hnu-kb 8401），从覆盖缺口生成、校验并产出待审批的
  评测题提案；`openkb-eval eval-content propose/apply` 完成 HITL 闭环，审批后
  写入新题卷 `QA-D1-EVOL`，不改动公共 `QA-D1`。首个真实提案
  `ECP-20261217-155631-4CFB15` 已生成。
- 合并统一前端：`/ui` 增加“统一工作台”和 EvalAgent 管理视图，接入最新 FastGPT
  适配器 `fg_whitebox` 与本地综合题库 `LOCAL-2026`，提供
  `FastGPT × LOCAL-2026` 直达评测入口；新增 `POST /api/agent/sync` 按需增量同步。
  经统一页面的运行时接口验证 `RUN-20261218-0001`（T0、3 题，退出码 0）。
- 将 EvalAgent 管理视图升级为完整工作台：五阶段状态流程、七个功能分区、运行批次
  详情/指标/日志、事件和变更单详情、报告档案、进化循环/档案，以及评测内容自进化
  提案视图（新增 `/api/agent/content-proposals`）；用无头 Edge 验证了分区切换与
  运行详情加载。
- 评测输出端新增 `agent_shared_input.py`：`metrics_run_adapter.py` 在评测完成后直接
  幂等写入 EvalAgent shared v1.3 输入（`eval/agent_input/shared_v13.sqlite3`），
  不再需要事后转换；不改智能体五阶段、模型字段或规则。新增测试用智能体现有
  `load_shared_batch()` 回读两周序列并验证目标线/指纹/状态映射。
- 评测输出接入显式目标线：新增 `config/metric_targets.json` 和
  `eval_targets.py`，`compute_via_pipeline/run_plan` 可传递 `MetricTarget`。
  `RUN-20261218-0004` 为 107 题 T0 formal 全量基线，shared 输入现有 22 个批次、
  262 条指标和 5 条目标线。当前 recall 样本不足、资产指标缺 CI，智能体按契约
  仍读为 `UNCERTAIN`/`RESULT_NOT_READY`，已如实记录，不伪造状态或周期。
- 新增 FastGPT 模拟快照多周序列：`fastgpt_snapshot_server.py` 在内存构造
  500/900/1300/1613 文档快照，`simulate_fastgpt_multiperiod.py` 逐期跑
  `fg_whitebox × LOCAL-2026` 107 题 T0 formal 并由 writer 写入 shared，模拟
  周次 10-05/10-12/10-19/10-26。`load_shared_batch()` 可读出 5 个多周期
  `MetricSample`（periods 3–4，values/sample_sizes/dataset_version 对齐）；
  仍为 UNCERTAIN，且语料指纹变化导致 comparison keys 不同，未伪造状态/指纹。
- 用 DeepSeek API 扩题形成 `LOCAL-2026-EXPANDED`（751 题；QA-D1/D2/D3
  各 220 题），重跑四期快照：三个 recall 指标每期 220 样本、带 CI 和目标线、
  状态为 MEASURABLE（red/green/formal）。`load_shared_batch` 可读多周期序列；
  语料增长导致的 comparison-key 差异仍需比较契约变更或冻结语料，未伪造指纹。
- 新增通用 Eval Provider（`openkb_eval.eval_provider` / `openkb-eval-provider`）：
  按 profile 暴露 dataset catalog、metric task/detail 与 probe 透传三接口；同一套代码
  已用 `fg_whitebox/fastgpt` 和 `anythingllm_whitebox/anythingllm` 两个 profile 验证，
  所有目标差异只在 profile，未改 EvalAgent 五阶段/规则/字段。
- 新增 FastGPT Agent-probe 适配器 `scripts/fastgpt_kb_agent_probe.py`（8092），
  把 kb_api `/search`/`/chat`/audit 转成 EvalAgent 只读 Probe 协议（**已于
  2026-12-20 被共享 `fg_whitebox` 适配器取代并移出主仓库**）；修复 provider
  async Probe proxy；补 T2 formal 扩题结果（RUN-20261219-0001，公开批次
  `889b679f…`）并用真实 shared 输入完成 `RUN-FASTGPT-PROVIDER-T2-006`
  COMPLETED 五阶段，产生 2 条 PENDING 的 fastgpt.retrieval 提案。
- 新增 `docs/语料增长趋势可比性方案_智能体组提案.md`：建议 shared provenance
  增加可选 `comparison_series`（controlled_corpus_drift），保留真实语料指纹，
  默认严格行为不变，供智能体组评审。
- **Agent 与指标计算共用 `fg_whitebox` 适配器（2026-12-20）**：新增
  `evolve/tools/probe_adapter.py`，直接从 `adapters/fg-whitebox/adapter.yaml`
  构建共享 `HTTPJSONAdapter`，Agent 只投影 query/retrieve/audit 到现有
  `ReadOnlyProbeObservation`，保留证据字段和 `acl_context`→`role` 映射；
  `config/agent.fastgpt.provider.yaml` 增加 `services.adapter_config`，移除
  `services.probe.base_url`。`fg_blackbox`/`fg_greybox`/`fg_whitebox` 按各自
  manifest 暴露能力，Agent 永不注册 inject/rollback。8092 服务已停用、
  `scripts/fastgpt_kb_agent_probe.py` 已归档，provider 的 FastGPT profile 移除
  `probe_base_url`。8092 下线状态下真实
  `RUN-FASTGPT-PROVIDER-T2-SHARED-001` 完成五阶段（2 LLM / 4 Probe）并写入
  管理库 run id 43、事件和 pending 提案。
- 将 `D:\openkb-eval\0-EvalAgent\agent` 的 Agent **运行源码**保留并内嵌在主仓库；
  旧 `core`/`cli` 仍映射为 `agent_core`/`agent_cli`；源目录中较旧代码不覆盖主仓库
  已有适配与修复。按用户要求，非运行的历史辅助资源（旧 `data/replay`、
  `data/kb/wiki_zh`、原版 docs/ADR/benchmark/vendor、原版支撑文档与占位模块）
  已移出主仓库，归档到仓库外目录，不再作为主仓库交付内容。
- 并入 0-EvalAgent 的 `evolve/` 智能体五阶段代码；旧版编排核心隔离为
  `agent_core/`，避免与最新 `core/` 冲突。设置 `OPENKB_EVAL_AGENT_DB` 后，
  控制台通过 WSGI 在 `/api/v1` 挂载智能体管理端；`serve.py` 默认启用本地
  `eval/agent_management.sqlite3`。同步带入默认 `config/`、`fixtures/` 与
  `data/local_rules/`，EvalAgent 诊断模型默认通过本机网关使用 `deepseek-v4.1-flash`；live 服务
  与评测侧运行数据的映射另列后续项。
- 报告中心最小接入：移植 `report/` 下的报告中心库（R2–R5 生成、`report_snapshots`
  归档、Markdown/PDF 导出）；`pipeline/evidence.py` 的 `ResultStore` 补齐
  `report_snapshots` / `report_agent_inputs` / `report_agent_directory` /
  `report_export_jobs` 表；`metrics_run_adapter.py` 默认把每条 RunResult（含 evidence）
  写入 `eval/report_store.db`（`--no-store` 关闭）；新增
  `report center inputs/runs/generate/list/show/export` CLI。
  新增 `report/input_builder.py`：从运行档案与本地题库 manifest 生成
  `eval/report_inputs` 的 datasets/systems，缺失的 changelog/IAA/系统版本/SLA 用
  `metadata_missing` 显式标记，报告打印“报告材料完整性”提示。R2/R3 已用真实 run 跑通。
- 分级测评补齐主入口、正式合同与运行时：`metrics_run_adapter.py` 新增
  `--trigger-level`、`--formal`、`--safety-replay`，把档位/正式合同/回放写入 RUN
  与 live progress；`pipeline` 执行桥按档位选码，T0 诊断回放接入非生成式
  `SafetyReplay`，并补 `scripts/tier_schedule.py` 显式 tick 调度入口；
  `TriggerScheduler` 支持任意档位且运行时通过它 claim/finish 触发；控制台新增
  `/run` 评测运行时页，可选 T0–T3、适配器、题库、题数上限、正式合同和 T0 回放，
  支持开始/停止、实时进度与日志尾；`/live` 显示当前档位；R1 门禁会从批次
  `trigger_level` 自动使用对应正式合同清单。补 `scripts/test_tiers.py` 的
  `--limit/--formal` 与准确选码统计。
- 报告中心补齐 R1/R5/R6 与控制台：新增 `report/gate.py` 与 `report center gate`，
  复用本地 `ci_gate`，门禁目标和历史基线分别支持 JSON 与档案批次，退出码即门禁
  结论；`metrics_run_adapter.py` 在批次落库后自动尝试 R5，`report center generate
  --input` 可补根因/建议；新增 `report center derive` 从 R3/R4 已确认正式分项派生
  R6（带可选双审记录）；新增 `/reports` 页面与 `/ui/api/reports*`，支持 R1–R6 总览、
  列表、详情、导出、按批次生成 R1–R5、门禁目标/基线、R5 材料、R6 派生。当前本地
  指标均为 observation 且未配置正式门禁目标，因此 R1 如实显示 inconclusive，R5
  在无异常时提示无需生成。
- 适配器自述补 `sut.name: fastgpt`；`metrics_run_adapter.py` 读取注册适配器时优先读
  磁盘 adapter.yaml，避免注册快照落后导致 RUN 的 tested_system 退化成 unknown。
- 交互演示页：`/demo/probes`（真实调用 query / retrieve / audit / inject→rollback）、
  `/demo/adapter`（模板或 YAML → 测试连接 → 保存并注册）、`/live`（实时指标进度）；
  `tests/unit/test_demo_api.py` 10 条离线回归锁定演示接口的返回字段与自动回滚。
- 适配器弹窗加「测试连通」：`POST /ui/api/adapters/probe` 对填写的端点发一次 GET，
  返回可达性、HTTP 状态、耗时、响应预览与判断提示（404 提示漏版本前缀、401/403 提示鉴权、
  重定向提示可能填成了控制台首页）。`trust_env=False`，与适配器的请求口径一致——浏览器代理通了
  不代表评测进程也通。本仓探针用 `HTTP 200 + ok:false` 报错，接口会识别这种错误包络，
  不会误报成"正常响应"。编辑已有适配器时可复用 `.token` 里的令牌。
- 适配器支持**编辑与删除**：`PUT /ui/api/adapters/{name}`、`DELETE /ui/api/adapters/{name}`，
  卡片底部两个按钮，改完自动重拉列表刷新卡片。编辑复用注册弹窗（名称/模式/能力/端点/令牌），
  目录名固定不可改（避免引用失效），令牌留空表示沿用已有 `.token`；删除前有二次确认，
  只允许删 `adapters/` 下一层，`..`、带斜杠的名字一律拒绝。
- 适配器管理支持**注册**：`POST /ui/api/adapters/register` + 表单弹窗（名称 / 接入模式 /
  capability 声明 / 接入端点 / 授权令牌）。服务端按模式卡能力上限（黑盒 query+retrieve、
  灰盒 +audit、白盒全开），inject 必须与 rollback 成对，声明 audit 或 inject 必须有令牌；
  令牌只写 `adapters/<slug>/.token`（0600 + gitignore），`adapter.yaml` 里只留 `token_env`。
  生成的端点路径是约定模板，注册后按被测系统实际接口改 YAML。
- 控制台按原型补齐三个页签，全部只读真实数据：
  `评测运行`（当前批次 + 逐指标完成度 + 由 RUN 回放的执行记录 + 评测任务/历史表）、
  `适配器管理`（`adapters/*/adapter.yaml` 配置 + 最近一次 conformance 的 PASS/FAIL/N/A 与可达指标）、
  `数据集管理`（13 卷题量、影响指标、与最近 RUN 是否同版、卷内题目分页抽样）。
  新增 `GET /ui/api/adapters`、`GET /ui/api/datasets`、`GET /ui/api/datasets/{name}/cases`；
  `/ui/api/runs` 列表补 `adapter` / `label` / `elapsed_s` / `n_files`，列表页不必逐条拉详情。
  数据集页的"是否同版"用 `file_sha256(cases.jsonl)` 现算再比——manifest 里登记的是另一套
  内容哈希，直接比会把 13 卷全部误报成"改过"。
- `serve.py` 启动时把 `src/` 加进 `sys.path`：未 `pip install -e` 时 `/ui/api/metrics`
  等接口会直接 500（`ModuleNotFoundError: openkb_eval`）。
- `scripts/metric_change_experiments.py` 去掉写死的 `D:\OpenKB\.venv` 解释器路径，
  改用当前解释器；`--baseline` 留空时自动取 `eval/runs` 下最新一条 RUN。
- `preview.py` 改为**真实后端**入口：直接跑 `openkb/service.py` 的 FastAPI 应用
  （检索 / 问答 / `/probe/v1` / `/ui/api/*` 全部现场计算），缺嵌入模型时自动把
  `retrieval` 与 `probe` 的检索器切到 bm25，页面里同步置灰 dense 选项。
  原快照回放版保留为 `preview_snapshot.py`（离线只读演示）。
- `scripts/upload_to_maiya.py` 新增 `--skip`（按通配符跳过文件），用于只传知识库
  文本、不传 `vectors.npy` 与备份。
- 控制台新增「指标算法」页签：`GET /ui/api/algorithms` 用 `inspect.getsource`
  自省真实计算函数（扩展内核 38 语义 + 原生 no_citation/citation_accuracy +
  探针 p95 + bench 通道 recall/ndcg/mrr/hit/bootstrap_ci），并关联最新 RUN 的
  取值。页面展示的算法与 RUN 实际执行的逐字相同，杜绝"页面公式与实现漂移"。
- 控制台新增「智能体」三个页签：`快照趋势`（SNAP + 单指标趋势）、`根因证据`（R5 归因）、
  `提案案例`（提案审批与归因案例，含 JSON 新建入口）。全部调用 `/agent/v1/*` 真实接口，
  不再只覆盖 bench 与 RUN 两条通道。
- `scripts/metric_change_from_runs.py`：把两条 `metrics_run_extended.py` 的 RUN
  写成 MCH 指标变化记录，覆盖全部 23 个编号（原来 `bench run` 通道只产出 5 个检索指标，
  控制台「指标变化」页因此只有 5 行）。RUN 的 naive 时间戳会补本机时区，
  避免与 UTC 的 changelog 窗口错开 8 小时；同 (op, at) 的事件去重。
- `docs/预览部署说明.md`：子路径托管的坑（内联资源、`_pv` 令牌、bm25 退化）与排障。
- RUN 记录新增 `components`：一个编号下的**全部**语义拆解（38 项），不再只留代表项。
  `M1-06` 现在带 8 项（实体/关系 P·R·F1、schema 符合率），`M3-02` 带 4 项。
  台账仍是"一个编号一行"以便跨 RUN 对比，拆解挂在行下，供看口径细节。
- 控制台「指标 RUN」支持展开子项，行名后标 `原生` / `扩展` 表示取值来源；
  总览与产物列表同时显示"编号数 / 计算项数"。
- 报告 markdown 新增「扩展指标全量（N 个计算项）」附录。
- `openkb/probe.py` 新增 `SCOPE_HANDLERS`：audit 的 scope → 实现函数映射，
  **"某个 scope 实现没实现"从此只有这一处事实源**。`UNIMPLEMENTED_SCOPES`、capability 的
  `audit_scopes_detail[].implemented`、请求期的 1004 判定都由它推导。
- `tests/unit/test_scope_declaration.py`（10 条）：锁死"实现表 ⊎ 未实现集 = 已知枚举"、
  "声明 == 代码事实"、"没有 handler 不许静默返回 null"三条不变量。
- 智能体组（EvalAgent）数据与接口：指标快照 `SNAP-…`、子集派生与 `run subset` 补测、
  R5 归因**证据包**（指标变化 + changelog + 探针错误，不下结论）、
  提案/案例存储与 schema 校验（`PROP-…` / `CASE-…` / `APL-…` / `decisions.jsonl`）、
  R2 水位周报。
- CLI：`snapshot` / `dataset` / `run` / `evolve` / `report` / `agent`；
  HTTP：`/agent/v1/*`（契约清单、Schema、快照、证据、提案、案例、报告），
  可选 `OPENKB_AGENT_TOKEN` Bearer 鉴权。
- 契约文档：[docs/智能体组接口契约.md](docs/智能体组接口契约.md)。
- 说明：感知规则、规划、LLM 归因与提案起草由智能体组负责，评测侧仅提供数据与接口。

### Changed

- `conformance` L1-07：不再写死"`extraction` 未实现"。改为从被测方 capability 的
  `audit_scopes_detail` 推导能力缺口——声明了 `implemented=false` 的必须回 1004；
  目标声明全实现时改用反向断言（已实现的 scope 不得回 1004），不留空过。
  这条修复的是一次真实漂移：`extraction` 实现之后，用例仍按"未实现"去打它，
  拿到 `2004` 判 FAIL，而 mock 仍声明未实现，所以只在真实服务上暴露。
- `audit` 的错误码优先级：能力缺口（1004）先于参数校验（1002）。某个 scope 没实现时，
  调用方不必知道它的入参长什么样，也不该因为"没带 target"被怪成参数错。
- 按《接口表 2026-11-07》对齐探针：rollback 新路径 `/probe/v1/inject/rollback`；
  `source_meta` → `source_metadata`；`chunk_id` 顶层化；返回序列即排名，不再按 score 重排；
  audit 增加 `page`/`page_size`/`target`，`acl_model` 块名；capability 不再加载 KB。
- `QueryResult.detection_signals`；`AuditReport` 增加分页与 target。

### Fixed

- 恢复 `report/r1_ci.py` 的 JSON / Markdown 报告实现与 `run subset` 的 `B:recall@5`
  快照导出；修复公共基线集集成测试 `test_report_written`。恢复 r1 后，
  `tests/unit/test_subset.py` 从"骨架期不导出快照"恢复为"补测后导出快照"的断言。
- `/ui/api/algorithms` 的函数去重范围错了：跨编号共用计算函数时（M1-01..M1-04
  都用 `compute_recall`），全局去重让 M1-02 起掉进「未映射到计算函数」兜底；
  同编号多语义（M1-06 的 8 项）也没归并上——组件里存的是解析后的全名，
  而比对用的是 mapping 短名。改为编号内去重 + `ref` 短名归并，并补 3 条回归测试。
- 控制台在**第三方 iframe**（IDE 预览面板）里全部 401：平台的进站令牌被 302 换成
  `pv_<id>` cookie（`SameSite=Lax`），iframe 里浏览器不发送，而 `?_pv=` 已从地址栏
  抹掉，页面无从得知令牌。改为服务端从请求 Cookie 头取令牌、渲染进 `window.__PV__`，
  页面垫片再补到同源请求与链接上。顺带加 `/_pvh` 诊断端点（只回键名）。
- 控制台总览把 **mock 固定装置**的能力当成被测服务的契约展示：归档按时间倒序时，
  最后跑的是 `--targets mock`，于是 `extraction` 明明已实现却显示「未实现」。
  现在 `/ui/api/overview` 把只含 mock 的归档排到后面，前端也优先选非 mock 目标，
  并在面板上标出目标名（`openkb` / `mock`）。
- `/search`、`/answer` 在缺嵌入模型时抛 `FileNotFoundError` 变 500 堆栈。
  改为 503，并说明"可改用 retriever=bm25"——能力缺失要说清楚，不能装作服务坏了。
- `QA-D4` 6 道不可答题的关键实体在换库后出现在语料里（`撒哈拉沙漠`、`马拉松` 等），
  "不可答"前提不再成立，M1-08 会被这些题污染。已替换为语料中确证零出现的实体
  （`喀拉哈里盆地`、`铁人三项` 等），并保留零出现的自检。
- `tests/unit/test_refusal_and_security_sets` 写死 `kb/demo_zh_wiki`，换库后
  直接 FileNotFoundError；改为取配置默认库 / kb 下第一个完整库。
- `tests/integration/test_probes` 断言 `freshness_coverage == 0.0`，那是"语料没有
  `updated_at`"时代的事实；改为断言区间 + 与 `missing_fields` 的一致性。
- capability 的 `extraction` 声明自相矛盾：`implemented: true` 而 note 写着"本实现未实现，
  请求一律 1004"。note 改为由实现表推导，实现即无"未实现"字样。
- `KNOWN_SCOPES` 里 `extraction` 重复出现两次（`AUDIT_SCOPES` 已含它，再相加）。
  靠 dict/集合兜底没暴露，但会让 capability 遍历与非法值判定各多跑一遍。
- 控制台「指标变化」页一直停在“读取指标变化…”：`app.js` 中 RUN 详情的
  `renderMetrics()` 覆盖了指标变化的同名渲染函数；RUN 侧重命名为 `renderRunMetrics()`，
  静态资源版本升到 `0.2.4`，并补 3 条静态回归测试。

## [0.1.0] - 2026-10-30

### Added

- 四探针契约（`query` / `retrieve` / `inject` / `rollback` / `audit`）的客户端与一致性套件。
- 能力协商与“能力 → 可达指标”矩阵；不可达指标一律给原因，不输出估计值。
- 通用 HTTP/JSON 适配器与参考 OpenKB 适配器；适配器注册表。
- 指标引擎：文档级 recall@K、nDCG@10、MRR、拒答准确率、无引用率、引用准确率、
  embedding 一致性；Wilson / 正态近似区间与目标线灯规则。
- RUN 证据记录（SQLite 外置的 JSON 归档）与公共基线集评测报告（JSON + Markdown）。
- `pub-zh-wiki-v1` 公共基线集：500 篇语料 / 192 题 / 192 条 qrels，语料随题发行。
- 适用性门：目标库未导入基线语料时返回 `corpus_mismatch` 并以退出码 2 拒绝出分。
- CLI：`capability` / `conformance` / `adapter` / `query` / `retrieve` / `bench`。

### Changed

- 仓库改为 `src/` 布局，`openkb_eval` 拆为 `core` / `probes` / `adapters` / `datasets` /
  `metrics` / `engine` / `report` / `judge` / `cli` 子包；对外 import 路径见 `docs/代码文件说明.md`。
- 新增 `pyproject.toml`，可用 `pip install -e .` 安装，命令入口 `openkb-eval`。

### Known limitations

- 只测检索与可判定的问答指标；抽取、投毒、越狱、PII、MIA 等仍为 N/A（附原因）。
- `evolve/`、`report/r2..r5`、`engine/scheduler`、`datasets/schema` 等为骨架，
  调用会抛 `NotImplementedError`，路线图见 `ROADMAP.md`。
