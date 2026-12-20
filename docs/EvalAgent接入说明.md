# EvalAgent 接入最新项目说明

> 更新：2026-12-17
> 智能体代码已合并进当前仓库 `src/openkb_eval/evolve/` 与 `src/openkb_eval/agent_core/`。旧 `0-EvalAgent` 目录已移出工作区归档，不再是当前项目实现或参考来源。

## 已接入的内容

- `src/openkb_eval/evolve/`：智能体五阶段闭环、规则、工具、LLM 客户端、管理端，以及其 README、YAML 默认场景 / 规则、Metric JSON Schema 与 SQL 文件。
- `src/openkb_eval/agent_core/`：智能体依赖的旧版编排核心。它和最新项目现有的 `core/` 是两套不同模型与错误体系，不能直接替换。为不改动最新代码，旧核心被放在独立命名空间，`evolve/` 的导入已从 `openkb_eval.core` 映射到 `openkb_eval.agent_core`。
- 智能体默认运行资源：`config/`（含 rules、metric definitions/registry）、`fixtures/`（场景）和 `data/local_rules/`。`config/agent.yaml` 只保存密钥环境变量名，不保存真实密钥；其中 EvalAgent 的 LLM 默认值已指向本机网关的 `deepseek-v4.1-flash`。
- 旧预览入口 `app.py`、`stage_demo.html`、`visualize.html`，以及 `data/wiki_e2e/` 和 QA-D3 联调数据已迁入最新仓库。
- 旧智能体 CLI 放在独立的 `openkb_eval.agent_cli` 包中（`demo`、`demo-real`、`check-config`、`replay-history`）。`openkb-eval` 主入口会把这四个命令转发到该包，同时保留 `openkb-eval-agent` 别名；原有其它 `openkb-eval` 子命令不变。
- Agent 的 65 个测试文件、fixtures 和 `conftest.py` 已迁入当前 `tests/` 树，和适配器组原有测试在同一个 pytest 会话中运行。
- 最新项目的 `core/`、`probes/`、`metrics/`、报告中心和现有 Web 页面均未改动原有业务逻辑。

这样做的目的：保留智能体的原始编排语义，同时让最新项目的评测代码继续按原路径运行，避免用旧版 `core/` 覆盖最新核心。

## 管理 API 挂载

智能体自带的 Flask 管理蓝图通过 WSGI 挂到现有 FastAPI 控制台：

- 挂载点：`/api/v1`
- 启动方式：`python serve.py`（`run_all.py` 也走该入口）
- 默认 DB：`eval/agent_management.sqlite3`
- 开关：`OPENKB_EVAL_AGENT_DB` 为空字符串时不挂载；未设置时直接运行 `uvicorn openkb_eval.service:app` 也不会挂载。
- `serve.py` 同时为智能体诊断模型设置本机默认值（`OPENKB_EVALAGENT_LLM_*`），并为 LLM 裁判设置 `OPENKB_EVAL_JUDGE_*`；两者都通过本机网关调用 `deepseek-v4.1-flash`，配置段保持隔离。

可用接口包括 `/api/v1/runs`、`/api/v1/events`、`/api/v1/change-requests`、`/api/v1/reports/summary` 等。它们由当前仓库的 `evolve/management/` 提供，请求角色、响应包络与详细字段以本说明和当前接口定义为准。

示例：

```powershell
python serve.py
# 再访问
# GET http://127.0.0.1:8100/api/v1/runs
# Header: X-Role: viewer
```

挂载实现见 `src/openkb_eval/agent_api.py`。由于蓝图和当前控制台框架不同，这里使用 FastAPI/Starlette 的 WSGI 适配层；不改变现有 `/api/*` 和 `/ui/*` 路由。

## 最新评测数据同步

控制台启动时，`agent_api` 会把最新项目的 `eval/report_store.db` 投影到管理库（`OPENKB_EVAL_AGENT_SYNC=0` 可关闭）：

- `eval_batches` → `run` / `run_metric` / `run_dataset` / `adapter` 快照与 `run_log`；
- `report_snapshots` → `report`（R1/R2/R5 等报告类型保留）。

同步是幂等的（按原 batch_id / report_id 跳过已存在行），不写入或修改最新项目的结果。当前运行中的管理 API 已能看到最新 `report_store.db` 的 17 个评测批次和 12 份报告摘要；`/api/v1/events`、`/api/v1/change-requests` 等智能体自产数据仍只来自真实诊断运行，当前保持空态。

## 真实五阶段联调（已验证）

以下为探针诊断的联调验证记录；本次新增的**评测内容自进化**走下一节的 KB-first 路径，只读 `kb-systems` 知识库，不依赖这里的参考 SUT。

本次本机运行的三个联调服务：

- Probe：当前 FastGPT 联调使用 `adapters/fg-whitebox/adapter.yaml` 指向的 `http://127.0.0.1:8091`；旧 SUT/8120 说明仅保留作历史记录，不是当前项目方向。
- Metric：`http://127.0.0.1:8782/api/v1`
- Dataset Catalog：`http://127.0.0.1:8790`

最新仓库的 `openkb_eval.evolve.demo` 使用 `data/wiki_e2e/agent.wiki.yaml`、`wiki_multi_hop_rules.yaml` 与 QA-D3 回放输入验证了真实联调：

- 切换到最新 facade 探针之前的 `RUN-WIKI-LIVE-010`（使用 A 侧旧探针）终态 `COMPLETED`，五个阶段全部完成，产生 `PENDING` 提案（只登记，不执行变更）。
- 探针切换到最新 `openkb-facade` 后重新运行 `RUN-WIKI-LIVE-011`：依赖来源仍为 `llm=online / probe=live / metric=live / dataset=live`，完成到 `PERCEIVING/PLANNING/ACTING/ATTRIBUTING`，终态为合法结果 `INSUFFICIENT_EVIDENCE`（没有接口错误）。

`data/wiki_e2e/run_live_win.ps1` 和 `run_live.sh` 已改用新的 `openkb-eval demo` 入口。

## 评测内容自进化（KB-first）

评测内容自进化路径只读知识库 HTTP API（默认 **FastGPT kb_api 8091**；仍兼容 `kb-systems` 的 `/v1` 接口），不调用参考 SUT，也不写被测库。Agent 从最新知识库找出尚未被现有题卷覆盖的文档片段，用模型起草同域事实检索题，再经过确定性校验生成提案：

1. FastGPT 模式读取 `/version` 和分页 `/chunks`（映射 `docKey/chunkKey/title/text`，跳过 `__eval_inject__` 注入块）；`kb-systems` 模式仍读 `/v1/info`、`/v1/chunks`；按现有 `eval/datasets/*/cases.jsonl` 的 `gold_doc_ids` 算覆盖缺口；
2. 调 Agent 的 LLM 生成 `question` / `reference_answer` / `evidence_quote`；
3. 校验问题非空且去重、gold 文档来自未覆盖文档、答案与引用逐字来自知识库片段；
4. 写入 `eval/content_proposals/ECP-*.json`，状态 `PENDING`，等待人工审批；
5. 审批后 `apply` 只追加到新的自进化题卷 `eval/datasets/QA-D1-EVOL/`，并写 `manifest.json`、`_history` 与 `evolution_log.jsonl`；公共基准卷（如 `QA-D1`）不被修改。

当前已从最新 FastGPT KB 生成一条真实提案：`ECP-20261220-112654-6F9726`（1 道候选题，零拒绝；KB 版本 `ec7d57363c7795cb`，来源 `fastgpt`）。查看与审批：

```powershell
cd D:\openkb-eval\_gitee\openkb-eval-main
# 重新生成候选题（默认取 FastGPT kb_api 8091；需要模型密钥环境变量）
python -m openkb_eval eval-content propose --limit 1
# 旧 kb-systems API 仍可显式指定
python -m openkb_eval eval-content propose --kb-url http://127.0.0.1:8402 --kb-name wiki-kb --kb-protocol kb-systems --limit 1
# 人工审阅提案后应用；也可直接用文件路径
python -m openkb_eval eval-content apply eval\content_proposals\ECP-20261220-112654-6F9726.json
```

该路径的单元测试覆盖 KB 分页、覆盖缺口选择、确定性校验、提案生成不写数据集、审批后追加与 manifest/历史记录，以及二次应用拒绝。知识库服务需先启动；`kb-systems` 的模型目录可用本机 BGE 目录（本机为 junction）补齐。

## 统一前端页面

统一入口是 **http://127.0.0.1:8100/ui**（根路径 `/` 返回同一页面）。页面顶部提供“开始评测 / 实时进度 / 报告中心 / EvalAgent 管理”，并新增：

- **统一工作台**：显示知识库为最新 FastGPT（`fg_whitebox`，8081/8091 模型与 KB API 在线）、题库为本地 `LOCAL-2026`（107 题）、EvalAgent 同步的批次与报告数量；按钮“FastGPT × LOCAL-2026 开始评测”会带参数打开 `/run` 并预选正确适配器和题库。
- **EvalAgent 完整工作台**：五阶段流程条下方提供“总览 / 运行批次 / 感知事件 / 变更审批 / 归因与进化 / 报告档案 / 内容自进化”七个分区；运行批次可展开数据集、指标明细和运行日志，报告/事件/变更单可看详情，进化档案展示闭环统计与当前循环，内容自进化展示 `eval/content_proposals/ECP-*.json` 的候选题、原文引用和待审状态。空数据分区显示具体原因和触发条件，不编造数据。
- **Agent 数据范围**：读取 `/api/v1/runs/history`、`/runs/{id}`、`/runs/{id}/logs`、`/events`、`/change-requests`、`/evolution/loops/current`、`/evolution/loops`、`/evolution/archive`，以及 `/api/agent/content-proposals`；当前只读查看，审批/驳回/撤销/复测等写操作需要配置可信身份后通过管理 API 执行。
- **按需同步**：`POST /api/agent/sync` 把最新 `eval/report_store.db` 增量同步到 Agent 管理库；统一页打开概览或 Agent 视图时自动触发，控制台启动时仍会做一次幂等同步。
- **运行时直达**：`web/run.html` 支持 `?adapter=...&dataset=...` 参数；默认选择 `fg_whitebox` + `LOCAL-2026`。

实际通过统一页面的评测接口跑了一次小样本验证：`RUN-20261218-0001`，`fg_whitebox × LOCAL-2026`，T0、limit=3、退出码 0，产生 4 个有值指标项，并已同步到 EvalAgent 管理端（17 个批次）。

## 评测端直接生成 Agent shared 输入

评测完成后不再做“事后转换”。`scripts/metrics_run_adapter.py` 在保存 RUN 和 `report_store.db` 后直接调用 `src/openkb_eval/agent_shared_input.py`，把批次写入 EvalAgent 已有的 shared v1.3 输入：

- 默认路径：`eval/agent_input/shared_v13.sqlite3`；可用 `OPENKB_EVAL_AGENT_SHARED_DB` 覆盖；
- 每个 `eval_batches.batch_id` 映射为 shared `run.run_code`，每条指标结果映射为 `run_metric` 的 `caliber_json.scopes`，数据集、证据、版本/指纹、样本量、CI、状态和指标版本一并写入；
- 写入按 `batch_id` 幂等，重复执行跳过；现有 30 个批次、338 条指标、5 条目标线已写入 shared 输入，后续新评测会自动追加；
- 没有修改智能体的 `MetricSample`、`PerceptionInput`、`Incident`、规则求值或五阶段代码。

### 目标线与正式状态

评测端已接入显式目标线：`config/metric_targets.json`（值来自既有设计要求/EvalAgent shared 样本），`scripts/metrics_run_adapter.py --targets` 默认读取并传到 `compute_via_pipeline → run_plan → run_batch`。目标线是：

- `recall_in_domain >= 0.9`、`recall_cross_domain >= 0.9`、`recall_multi_hop >= 0.5`
- `stale_doc_rate <= 0.05`、`embedding_consistency = 1.0`

已跑 `RUN-20261218-0003`（107 题、T0、formal、未带目标线）和 `RUN-20261218-0004`（同一全量设置、带目标线），均退出码 0。带目标线后的主批次 `b4fbf2359ba0499abb271453b3ddbacf` 回读到 17 个 `MetricSample`，5 个目标线已生效、对应 `comparison_issue` 已清空。

扩题前的 107 题数据不能产出 `MEASURABLE`：

- recall 因 LOCAL-2026 中对应 QA 子集有效样本仅 4–8 条，被评测器按自身策略判为 `diagnostic`（不足 100，仅供计算联调）；
- `stale_doc_rate`（n=1319）和 `embedding_consistency`（n=14）虽为 formal 且已有目标线，但评测器明确“不提供置信区间/不足 200 不出灯”，状态为 `observation`，共享读取按契约判为 `UNCERTAIN`。

这是评测端正式资格策略的真实结果，不能用 writer 伪造。下文使用 DeepSeek 扩题后的 `LOCAL-2026-EXPANDED` 使三个 recall 指标真实达到 `MEASURABLE`。

### 周期与入口验证

- 12 月 15 日和 12 月 18 日的真实 FastGPT 全量批次都落在 2026-12-14 同一周，同周多次不会形成两个周期；下面用模拟快照和人工周次形成正式多周期序列。
- 扩题前的小样本回读为 `UNCERTAIN`；扩题后 recall 三指标已为 `MEASURABLE`，入口验证见下文。

## 模拟 FastGPT 多周期序列

为验证 Agent 趋势读取，新增：

- `scripts/fastgpt_snapshot_server.py`：复用 FastGPT bridge 的 `Corpus` 和 HTTP Handler，在内存里按 docKey 构建非注入语料快照（不修改 FastGPT 数据库，8091 原服务保持运行）；
- `scripts/gen_deepseek_qa_expansion.py`：用 `deepseek-v4.1-flash` 扩题，原 107 题不覆盖，写新题卷 `eval/datasets/LOCAL-2026-EXPANDED/qa.jsonl`；
- `scripts/simulate_fastgpt_multiperiod.py`：逐期启动快照 → 用同一 `fg_whitebox × LOCAL-2026-EXPANDED` 跑全量 T0 formal → 现有 writer 自动写 shared → 只对新增模拟批次的 shared `run` 日期调整到人工周次，真实批次不覆盖；记录在 `eval/agent_input/simulation_manifest.json`。

扩题卷在 107 道原题上新增 644 道：QA-D1 4→220、QA-D2 6→220、QA-D3 6→220。生成题是检索题，不带 `answerable`，避免污染拒答对照卷；原题保持不变。生成清单 `eval/datasets/LOCAL-2026-EXPANDED/generation_manifest.json` 记录模型、提示版本、数量与 SHA-256。新题卷 sha256 前缀为 `ed723a175597a21a`。

| 期 | 文档条目 / 唯一 docKey | 块 | 模拟日期与周次 | 语料版本 | 主批 batch_id / run_code | RUN |
|---|---|---:|---|---|---|---|
| 1 | 500 / 496 | 2355 | 2026-10-05 | `22a2ed1f4b586d0b` | `4a53ec74bb144725a2dbde51f53c5685` | RUN-20261218-0009 |
| 2 | 900 / 894 | 4216 | 2026-10-12 | `71719c3d576fc85f` | `ec3d7f5ea5d54bffb89daa1de3c4b214` | RUN-20261218-0010 |
| 3 | 1300 / 1288 | 5865 | 2026-10-19 | `8f7632fd4e9369ac` | `dd67ef47585f4137acf666c039e1a552` | RUN-20261218-0011 |
| 4 | 1613 / 1597 | 7198 | 2026-10-26 | `c6390efdbf7851de` | `aa319cc17e4d473a8caf24d9777b98bf` | RUN-20261218-0012 |

每期还有一条私有轨道批次，完整 ID 在 `simulation_manifest.json`。扩题卷版本四期都是 `ed723a175597a21a`；主批次上按指标口径的 `MetricSample.dataset_version` 为 `QA-D1@ed723...`、`QA-D2@...`、`QA-D3@...`、`QA-D7@...`，同一指标的各期 `point_dataset_versions` 完全一致。模拟日期刻意早于真实批次，避免后续真实 anchor 的历史窗口混入模拟期。

使用既有候选规则 `config/rules/retrieval_weekly_review.yaml`（`preview=True`）和 `load_shared_batch(shared, "aa319cc17e4d473a8caf24d9777b98bf", ruleset)` 回读：17 个 `MetricSample`，其中 5 个 `periods >= 2`：

- `recall_cross_domain`：4 个周期（10-05、10-12、10-19、10-26），values `0.7818 / 0.6227 / 0.5909 / 0.5864`，sample_sizes `220/220/220/220`；
- `recall_in_domain`：3 个周期（10-12、10-19、10-26），values `0.6364 / 0.4545 / 0.3091`，sample_sizes `220/220/220`；
- `recall_multi_hop`：3 个周期（10-12、10-19、10-26），values `0.95 / 0.8955 / 0.8545`，sample_sizes `220/220/220`；
- 上述三个指标每期都是 `status=red/green`、`record_kind=formal`、有 CI、有目标线，`load_shared_batch()` 的 `result_statuses` 为 `MEASURABLE`；
- `ndcg` 与 `recall_summary` 也读出 3 周期，但当前没有对应目标线，比较问题仍记录。

趋势可比层仍有一个明确的契约阻塞：

语料从 500 增长到 1613，四期 `fingerprints.corpus` 必然变化，`point_comparison_keys` 每期不同（3 或 4 个 distinct keys）。`load_shared_batch()` 能读出 periods/values 且状态为 `MEASURABLE`，但 `PerceptionStage._check_comparability` 会返回“指标 recall_in_domain 的窗口内双指纹、范围、指标口径或生效目标线变化”，不会把这些增长期当成同口径趋势。没有用相同语料指纹绕过。

解决该冲突需要明确实验政策：若要保持现有 Agent 契约，只能冻结同一语料指纹做多周复测（增长快照作为独立里程碑，不能进入同一趋势窗）；若要评估“语料增长导致的指标下降”，则需 Agent 所有者扩展比较契约（例如声明实验序列 ID，并允许序列内语料版本变化，仍保留真实语料指纹；当前边界禁止改 Agent 字段/规则）。不能把不同语料的实际指纹写成相同值。

完整回读结果在 `eval/agent_input/simulation_readback.json`。用现有 `--mock --shared` 入口对最新 anchor 的 recall 切片也得到 `terminal_state=COMPLETED / PERCEIVING status=INCIDENT`（仅用 `wiki_multi_hop_rules` 的一期阈值联调规则，不代表多周期趋势），说明入口现在能消费正式、MEASURABLE 的样本。

## 通用 Eval Provider（任意适配器目标）

新增 `src/openkb_eval/eval_provider.py` 与 CLI 入口 `openkb-eval-provider`。服务层只读
profile、数据集文件、`report_store.db` 和可选的 Probe 上游，不包含任何 `fastgpt`
或适配器名分支；目标差异只来自 profile。

```powershell
python -m openkb_eval.eval_provider --profile config/eval_provider.fastgpt.yaml --port 8900
```

profile 字段：

```yaml
target_id: fastgpt
adapter_id: fg_whitebox
track: PUBLIC
dataset_dir: eval/datasets/LOCAL-2026-EXPANDED
dataset_file: qa.jsonl
report_store: eval/report_store.db
```

暴露 EvalAgent 的 Dataset Catalog 与 Metric 接口：

- `GET /api/v1/datasets/catalog`：从 profile 的 `qa.jsonl` 推导 dataset/version/count/track/group，按 `group` / `track` 过滤；
- `POST /api/v1/tasks/create`、`GET /api/v1/tasks/{id}/detail`、`GET /api/v1/metrics/{metric}/detail`：从 profile 指定的 `report_store` 读取已存在的评测结果，建任务时只绑定原 `batch_id` 和 `diagnostic_id`，不改 value、CI、status、qualification、record_kind；不重算、不造值；
- Eval Provider 只提供 Dataset Catalog / Metric 查询，不代理探针；旧 `/probe/v1/*` 透传已删除。Agent 直接复用共享适配器配置访问目标系统只读探针。

已用同一套 provider 代码验证两个 profile：`fg_whitebox/fastgpt`（`config/eval_provider.fastgpt.yaml`，扩题卷版本 `ed723a...`）与 `anythingllm_whitebox/anythingllm`（`config/eval_provider.anythingllm.yaml`，版本 `92b...`）。两者的 catalog 条目按各自题目文件和报告数据生成；FastGPT 的 `recall_in_domain` 返回原始 red/formal 值，anythingllm 的对应结果返回原始 observation/diagnostic 值。返回对象已通过 EvalAgent 的 `accepted`、`create`、`result` JSON schema 和 `DatasetCatalogItem` 校验。

配套 Agent 配置为 `config/agent.fastgpt.provider.yaml`：`services.target=fastgpt`、`services.adapter_id=fg_whitebox`，`services.adapter_config=adapters/fg-whitebox/adapter.yaml`，Dataset/Metric 仍指向 provider，`sampling.strategy=all`。Probe 直接复用指标计算的同一份适配器配置，不经过 provider。LLM 仍只走远程 DeepSeek 网关，不依赖本地 LLM。

边界：provider 的 Metric 接口只服务 report store 中已经存在的全量（`strategy=all`）结果；不会把 T0 结果伪装成 T2/T3，也不会把 diagnostic 结果升级成 formal。Probe 能力来自共享适配器的 manifest，Agent 只投影 query/retrieve/audit；即使使用 `fg_whitebox` 的完整配置，Agent 也永远不注册 inject/rollback，`fg_blackbox` 则只暴露 query/retrieve。

FastGPT 的 `kb_api` 原始 `/search`、`/chat` 不再由独立 Agent Probe 服务转换：`evolve/tools/probe_adapter.py` 的 `SharedAdapterReadOnlyProbeTransport` 直接使用 `adapters/fg-whitebox/adapter.yaml` 与指标计算共用 `HTTPJSONAdapter`，只暴露 query/retrieve/audit。旧 `scripts/fastgpt_kb_agent_probe.py`（8092）已移出主仓库并停用；provider 的 `probe_base_url` 配置也已移除。通用 HTTPJSONAdapter 负责请求模板、响应字段和错误归一；Agent 桥只负责只读过滤、`default_kb` 绑定、`acl_context`→`role` 映射和投影为 `ReadOnlyProbeObservation`。

### 真实 E2E 验收（2026-12-19）

- 用扩题卷最终 1613 篇快照跑 `RUN-20261219-0001`（T2 formal）：公开批次 `889b679fd0974f61b5f8901f70686910`，三个 recall 指标均为 220 样本、MEASURABLE；私有批次为 `57fa59af…`。
- 该 T2 批次写入 shared 后作为 `--shared` 感知输入，用 `config/agent.fastgpt.provider.yaml`、`--trigger-level T2` 跑真实 E2E。
- 最终 `RUN-FASTGPT-PROVIDER-T2-006`：`terminal_state=COMPLETED`，`completed_scope=/PERCEIVING/PLANNING/ACTING/ATTRIBUTING/EVOLVING`，实际依赖 `llm=online, probe=live, metric=live, dataset=live`；LLM 走远程 DeepSeek，不启动本地 LLM。
- 该次真实运行产生两条 `PENDING` 提案，`proposal_type=retrieval_config`，`target_component=fastgpt.retrieval`，记录在 `results/live-RUN-FASTGPT-PROVIDER-T2-006-*.sqlite`。
- 该历史 E2E（2026-12-19）用的规则仍是 `wiki_multi_hop_rules.yaml` 的一期联调阈值，不是正式趋势规则；它只用于验证 provider 三接口和五阶段链路。FastGPT 当前离线规则见下一条。
- 2026-12-20 共享适配器迁移后再验证：`RUN-FASTGPT-PROVIDER-T2-SHARED-001` 在 8092 已停止、provider 未配置 Probe 透传时 `COMPLETED`，真实调用 2 次远程 DeepSeek、4 次共享适配器 Probe；管理库 run id 43、事件 `INC-RUN-FASTGPT-PROVIDER-T2-SHARED-001` 和 1 条待审批提案可见。黑盒/灰盒/白盒能力分别按 `fg_blackbox` / `fg_greybox` / `fg_whitebox` 的 manifest 过滤，缺能力时不会伪造探针结果。
- 统一前端新增 **完整流程** 视图（`/ui#flow`，直达 `/flow`）：直接读取 `/api/runs`、`/ui/api/report-batches`、`/api/adapters` 与 EvalAgent `/api/v1/evolution/loops/current`、事件/提案 API，展示「fg_whitebox 共享适配器 → T2 formal 结果（889b…）→ shared v1.3 → 五阶段（新增自动链路后的当前 loop 为 #6 COMPLETED / LLM 2/40）→ 事件与 pending 提案」的真实链路；无真实运行数据时显示明确空态。
- **FastGPT 规则接管（2026-12-20）**：共享 T2 数据本身来自 FastGPT 研究生院知识库（1613 篇、fingerprint `c6390efdbf7851de`、`fg_whitebox`），旧 `WIKI-*` 只是历史 wiki 规则文件的 rule_id，不是数据来源。新增 `data/fastgpt_e2e/fastgpt_recall_rules.yaml`，用 FastGPT T2 formal 的真实目标线（同域/跨域 0.90、多跳 0.50、min_sample_size=200）替换 `wiki_multi_hop_rules.yaml`，并在 `config/agent.fastgpt.provider.yaml` / `agent.fastgpt.yaml` 中切换。同步修复 `--handoff-db` 忽略 `--max-rounds` 的问题。真实 FastGPT 规则运行 `RUN-FASTGPT-PROVIDER-T2-FASTGPT-002`：`COMPLETED`，五阶段全跑完，事件摘要为 `FASTGPT-RECALL-CROSS-DOMAIN-BELOW-TARGET` / `FASTGPT-RECALL-IN-DOMAIN-BELOW-TARGET`，生成 `PROP-RUN-FASTGPT-PROVIDER-T2-FASTGPT-002-01`（pending，`fastgpt.retrieval`）；当前 loop 为 `#4`。历史 WIKI 规则运行与旧事件/提案作为历史记录保留，不删除。
- **旧 WIKI 提案清理与 FastGPT 内容自进化（2026-12-20）**：管理库中由旧 WIKI 规则运行生成的 3 条旧变更提案已通过生命周期驳回（保留审计，不删除）；`eval/content_proposals/ECP-20261217-155631-4CFB15.json` 是更早的 `wiki-kb / wiki_zh` 内容自进化提案，已移到仓库外归档 `D:\openkb-eval\_archive\content_proposals_wiki_20261220`。清理完成后当时只剩 FastGPT 变更提案；后续自动演进运行又生成新的 pending。`eval-content` 的 `KbClient` 已支持 FastGPT `/version` + `/chunks`（默认 8091，`protocol=auto/fastgpt/kb-systems`），跳过 `__eval_inject__`，保留旧 kb-systems `/v1` 兼容；从真实 FastGPT KB 生成内容提案 `ECP-20261220-112654-6F9726`（`kb.name=fastgpt`、版本 `ec7d57363c7795cb`、1 个候选题通过校验），并显示在“内容自进化”页。

### 评测完成 → 自动真跑 Agent → 自动出提案（2026-12-20，已实测）

普通评测不再需要手工执行 `openkb-eval demo`。`scripts/metrics_run_adapter.py` 在写完 RUN、report_store 并成功同步 shared v1.3 后，会在同一个评测进程里调用 `evolve/agent_auto.py`：

- 只在 `--trigger-level T2/T3` 且 `--formal` 时进入自动链路；T0/T1、非 formal、runner 适配器与 Agent 配置不一致、找不到匹配 PUBLIC 批次，都会写入 skipped 状态并说明原因；
- 从 report_store 的 `eval_batch_runs`/`eval_batches` 选出本次评测、匹配 Agent 配置 `services.track` 与 trigger level 的正式批次；不会拿旧批次或 private 批次充数；
- 读取 shared v1.3 批次后使用 `HandoffEvolutionRuntime` + 真实 FastGPT 共享适配器 + Provider Metric/Dataset + 远程 DeepSeek 直接跑五阶段；不是 `demo` CLI、不是 Mock；
- 默认最多 3 轮（`OPENKB_EVAL_AGENT_AUTO_MAX_ROUNDS`，也可设为 1+），每轮由 Agent 根据上一轮归因不足自动补查；仍不足则如实终态，不伪造提案；
- 自动 Agent run id 为 `AUTO-<评测 RUN id>`；生成的事件、run log、提案直接写入 `eval/agent_management.sqlite3`；
- 自动状态落 `eval/agent_auto_runs/<评测 RUN id>.json`，包含 state/reason/batch/terminal_state/proposals；同一评测 run 重复进入会因状态文件与管理库 run 查重而跳过；
- `OPENKB_EVAL_AGENT_AUTO=0` 可关闭自动触发；默认 `1`。默认 Agent 配置为 `config/agent.fastgpt.provider.yaml`（`OPENKB_EVAL_AGENT_CONFIG` 可覆盖）；默认管理库 `eval/agent_management.sqlite3`（`OPENKB_EVAL_AGENT_DB` 可覆盖）。`serve.py` 还为本机控制台补了 Agent metric token 默认值。

真实验收：`RUN-20261220-0001`（751 题，T2 formal）自动触发 `AUTO-RUN-20261220-0001`，评测进程确实写入事件 `INC-AUTO-RUN-20261220-0001` 并跑了 2 轮真实 DeepSeek/Probe，但该次模型判 `INSUFFICIENT_EVIDENCE`、0 提案（如实记录，未伪造）。随后 `RUN-20261220-0002`（660 题前缀，仍覆盖 QA-D1/D2 各 220 题，T2 formal）自动触发 `AUTO-RUN-20261220-0002`：`COMPLETED`，五阶段全跑完，写入 run `AUTO-RUN-20261220-0002` 及 baseline，事件 `INC-AUTO-RUN-20261220-0002`，自动生成 2 条 pending 提案 `PROP-AUTO-RUN-20261220-0002-01`（`fastgpt.retrieval`）与 `PROP-AUTO-RUN-20261220-0002-02`（`fastgpt.corpus`）；当前管理端 `loops/current` 为 loop `#6`、`waiting_approval`。第一条自动运行失败时也没有阻断评测结果；状态文件保留失败原因。

这次验收前曾遇到并修复两个真实接线问题：provider 的异步 `request.body()` 错误（导致 Probe HTTP 500），以及 FastGPT KB API 缺少 Agent Probe 的 `query/retrieve` 协议和 capability 的 `default_kb`。修复后 EvalAgent 自己的 `HttpxReadOnlyProbeTransport` 能解析 capability/query/retrieve/audit；这两项属于 8092 临时阶段的记录。共享适配器迁移后，默认链路改为 `SharedAdapterReadOnlyProbeTransport` 直接使用 `fg_whitebox`，不再依赖 8092 或 provider Probe 透传。

### Handoff 管理库桥接（2026-12-20 已修复）

`--handoff-db eval/agent_management.sqlite3` 的 live 写入链路已经跑通，新增 run
`RUN-FASTGPT-PROVIDER-T2-HANDOFF-001`（`COMPLETED`，一轮完成五阶段；真实远程
DeepSeek + 真实 FastGPT Probe）。统一管理库和 API 已能看到该运行、事件和两条
`PENDING` 提案。桥接修复包含：

- 提案证据校验接受 `handoff_evidence` 中的 `PROBE_RAW` 证据（此前错误地只查
  `evidence` 正式表；真实检索证据按设计仅进入完整行动归档，见
  `handoff_proposal_store.py`）；
- 真实 Handoff 复用 `latest-report:<target>/<adapter>` 规范适配器身份，避免与
  report_store 同步批次撞车；
- 兼容 provider 任务 `completed` 与 report-store 批次 `partial` 的状态口径；
- 真实 Handoff 的触发批次写入 `management_run_meta`，使管理端运行历史可见。

验收：`/api/v1/runs/history` 出现
`RUN-FASTGPT-PROVIDER-T2-HANDOFF-001-BASELINE`（run id 41）；`/api/v1/events`
返回 `INC-RUN-FASTGPT-PROVIDER-T2-HANDOFF-001`；`/api/v1/change-requests`
返回 2 条 pending 提案（`fastgpt.retrieval` / `fastgpt.corpus`）；
`/api/v1/evolution/loops` 返回 1 条 waiting_approval；run 41 关联 24 条 run_log。
执行前备份在 `D:\openkb-eval\_archive\agent_management_before_handoff_20261220.sqlite3`。
原 report_store 同步的两个 recall 数值未变；其 `status_light` 由通用同步器的
`green` 按真实规则阈值更新为 `red`，并补齐了正式 dataset 版本绑定。

语料增长趋势问题仍按单独提案处理，详见 `docs/语料增长趋势可比性方案_智能体组提案.md`。

## Mock 闭环验证

`config/agent.yaml` 的默认规则是 HNU 诊断规则，和跨域召回示例场景不匹配，因此直接执行 mock 会在感知阶段按设计中止。使用示例规则和场景即可跑通五阶段（MOCK，不调用真实模型）：

```powershell
python -m openkb_eval.evolve.demo --mock `
  --rules config/rules/example_rules.yaml `
  --scenario fixtures/scenario_cross_domain_recall.yaml `
  --run-id RUN-MOCK-MERGED-0001
```

已验证终态为 `COMPLETED`，完成范围为 `PERCEIVING/PLANNING/ACTING/ATTRIBUTING/EVOLVING`，产出 `PENDING` 提案（不执行变更）。

## 测试与验证

- 合并后的统一测试：`1290 passed, 58 skipped`（包含适配器组原有测试、Agent 的 65 个测试文件、评测内容自进化测试、Agent shared 输入/目标线测试及通用 Eval Provider 测试）。
- 新增接入测试：`3 passed`，覆盖 `/api/v1` 挂载、智能体模块导入，以及最新 report store 的 run/report 同步幂等性。
- Agent 迁移部分的 `tests/unit/evolve` 为 `574 passed`；统一入口的 `openkb-eval demo/--help`、`openkb-eval-agent check-config`、Mock 闭环和预览 `/api/scenarios`、`/api/run` 已通过。

## 边界与运行前提

1. **旧 SUT/0-EvalAgent 联调栈不再作为当前项目的启动或验收依据。** 当前项目按 `adapters/fg-whitebox/adapter.yaml`、Provider 与 `metrics_run_adapter.py` 的真实联调方式执行；旧目录已归档到工作区之外。
2. **管理端同步范围是运行与报告视图。** 最新 `report_store.db` 的批次/指标/报告已可见；智能体自产的 `event`、`change_request`、`attribution`、进化记录仍由真实诊断调用写入，当前为空。
3. **真实联调当前使用 wiki_zh 配置。** `config/agent.yaml` 的 `hnu_grad` 目标与 8106/8774/8002 服务当前不在线；已验证的 live 路径是 `data/wiki_e2e/agent.wiki.yaml`（8120/8782/8790，`adapter_mode=whitebox`）。
4. **密钥不进入仓库。** 模型密钥与本地服务 token 只通过未跟踪的本地文件或用户环境变量提供；`app.py` 只做 Mock 预览，不连接这些外部服务。

## 相关环境变量

```ini
OPENKB_EVAL_AGENT_DB=eval/agent_management.sqlite3

# EvalAgent 诊断模型；本机网关示例
OPENKB_EVALAGENT_LLM_BASE_URL=http://127.0.0.1:8090/v1
OPENKB_EVALAGENT_LLM_MODEL=deepseek-v4.1-flash
OPENKB_EVALAGENT_LLM_API_KEY=local-loopback
```

智能体当前自带的旧编排代码对 `str, Enum` 枚举风格会触发最新项目的 `UP042` lint 规则；为保持旧代码语义，保留原写法并通过 Ruff 的定向 per-file ignore（`agent_core/**`、`evolve/**`）处理，不改写五阶段逻辑。其余可安全自动修复的 import 排序、`UTC` 别名等已按最新仓库的 Ruff 规则修正。
