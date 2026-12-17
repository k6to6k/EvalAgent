# CLAUDE.md — 项目速览（给 AI 编程工具读）

> 本文件帮助 AI 编程助手快速、准确地理解本仓库。**动手前先读本文件 + README.md + adr/。**

---

## 1. 这是什么

**OpenKB-Eval** —— 开源的「知识库质量评测工具」。给它一个被测知识库的适配器，它输出一组
可解释、可复现、可审计的指标数字。

三条产品主张（不可违背）：
- **黑盒优先**：适配器抹平不同被测系统的差异。
- **确定性判分**：核心指标由确定性代码计算，**LLM 不参与分数计算**。
- **诚实的不完整**：探针缺失时标 N/A 并说明原因，**不隐藏、不伪造、不计入分母**。

## 2. 当前状态（至关重要，先读）

> **0.1.0 骨架期。只有 EvalAgent 五阶段闭环是真实实现，且 LLM 与工具都是 Mock。**

- 产出的**所有数字都是模拟数据**，不是真实评测结果。
- 不存在真实 Probe / Metric / Dataset 接入。
- `AgentRunLog` 带 `MockBoundary`，预览页强制显示 `[MOCK-RUN]`。
- 除 `evolve/`（Agent 内核）外，其余分层包（adapters/engine/metrics/probes/judge/report…）多为规划占位。

**改动任何"看起来能跑"的逻辑前，先确认它是不是 Mock。不要把 Mock 结果当成真实评测能力。**

## 3. 五阶段闭环（本仓库的核心，A 侧负责）

```
① 感知(Perception/B) → ② 规划(Planning/A) → ③ 行动(Action/B) → ④ 归因(Attribution/A) → ⑤ 进化(Evolution/B)
                        └────────── 多轮循环：证据不足时回到 ② 继续取证 ──────────┘
```

| 阶段 | 代码位置 | 是否调 LLM | 负责 |
|---|---|---|---|
| ① 感知 | `evolve/stages/perception.py` + `evolve/rules.py` | 否（纯确定性规则求值） | B |
| ② 规划 | `evolve/stages/planning.py` + `planning_prompt.py` | **是** | A |
| ③ 行动 | `evolve/stages/action.py` + `evolve/tools/` | 否（调探针/指标工具） | B |
| ④ 归因 | `evolve/stages/attribution.py` + `attribution_prompt.py` | **是** | A |
| ⑤ 进化 | `evolve/stages/evolution.py` | 否（校验+入队，**需人工审批**） | B |

**多轮循环**（`evolve/loop.py` `_run_multi_round`）：每轮完整跑 ①→②→③→④，再判回边。
- **每轮重新感知**是有意设计（`perception_key = {run_id}::r{round}`），不是 bug——补查要基于当下指标状态，复用旧快照会做错计划。
- 回边判定：归因只给信号（`signals_replan`），**停不停由 Runner 决定**，归因不自行调度。
- 每轮完整产物存进 `RoundRecord`（`recipe/action_report/attribution_output`），**按轮隔离不覆盖**。

## 4. 数据契约（改代码必须对齐）

核心模型全在 `src/openkb_eval/core/models.py`：
- `Incident`（事故单）、`EvalRecipe`+`RecipeStep`（诊断计划）、`StepResult`+`ActionReport`（行动结果）、
  `EvidenceRef`（证据）、`Attribution`+`AttributionOutput`（归因）、`ChangeProposal`（提案）、`AgentRunLog`（运行记录）。

关键约束：
- `EvidenceRef` 只存 ID + locator + summary，**不存正文**（正文落文件系统，库里存路径+哈希）。
- `ChangeProposal` 由**归因阶段生成**、进化阶段只校验管理，**不调用 LLM 起草**。
- 归因证据链里的 `evidence_id` **必须存在于本轮 `action_report.evidence`**，否则校验降级为证据不足。

## 5. 指标与规则标识

**本分支（`feat/agent_llm`）现状**（已合入联调版，含 `evolve/metric_ids.py` 三层映射）：

指标有**三套写法**，互转表在 `src/openkb_eval/evolve/metric_ids.py`：

| 写法 | 例子 | 用途 |
|---|---|---|
| 规范编码 `code` | `recall_cross_domain` | **内部一律用它**（调 `to_code()` 归一） |
| 页面别名 `web_response_id` | `cross_domain_recall` | 评测侧 HTTP 返回的部分字段 |
| 历史编号 `M1-xx` | `M1-02`（跨域召回）、`M1-07`（抽取幻觉率） | 本仓库早期代码/示例规则/夹具 |

- **改指标相关代码时，先 `from openkb_eval.evolve.metric_ids import to_code` 归一**，不要直接拿外部传入的 `M1-02` 或别名当键。
- 示例规则 ID 是 `EX-001` / `EX-002` / `EX-003`（`config/rules/example_rules.yaml`），**不是 `R-07`/`R-12` 之类——不要自造规则号**。
- 规则/阈值一律来自 `config/rules/*.yaml`，指标目录来自 `metric_ids.py` 的 `KNOWN_METRICS`。

## 6. 架构分层铁律（ADR-0001，违反即 CI 红灯）

- 五层：`core → probes → adapters → engine/metrics/evolve/report`。
- **禁止 core 反向依赖 evolve**；数据契约下沉 core（如 `core/tool_result.py`）。
- 同层不允许横向依赖；空层之间不允许连边。
- 运行 `lint-imports` 校验（CI gates 阶段门禁，红灯禁止合入）。

## 7. 代码规范（ec/QC，摘自 docs/CODE_STYLE.md）

- Python ≥ 3.10；**mypy strict 零错误**；**ruff 零告警**（`line-length=100`）。
- **禁止裸 except、禁止吞异常**；对外异常带探针名/请求标识/时间戳/错误码。
- 日志结构化 JSON，**禁止明文 PII / API 密钥 / 授权令牌 / 评测题原文**。
- 敏感信息禁止硬编码，走环境变量/secret；配置与代码分离。
- 提交：Conventional Commits + DCO sign-off（`Signed-off-by`）。

## 8. 怎么跑 / 怎么验证

```bash
# 装依赖（首次）
pip install -e ".[preview]"

# 跑全量测试（注意：CI 用 mypy strict，本地快速跑可用下面命令）
pytest tests/ -o addopts="" --no-header -p no:cacheprovider

# 跑 Mock 五阶段闭环 demo，打印摘要
python -m openkb_eval.evolve.demo

# 输出完整运行记录 JSON
python -m openkb_eval.evolve.demo --json

# 可视化工作台（真读后端 /api/run，改代码刷新即见真实产出）
python app.py     # 浏览器打开 http://127.0.0.1:8000/visualize
```

## 9. 关键入口文件

| 用途 | 文件 |
|---|---|
| 五阶段编排 | `evolve/loop.py` |
| 阶段实现 | `evolve/stages/*.py` |
| 数据模型 | `core/models.py` |
| 校验（计划/归因/提案） | `evolve/validator.py` |
| 感知规则 | `evolve/rules.py` + `config/rules/*.yaml` |
| 上下文/预算/多轮记录 | `evolve/context.py` |
| 运行日志落库 | `evolve/runlog.py` |
| Mock 工具（真实工具名） | `evolve/tools/mock_tools.py` |
| 场景夹具 | `fixtures/scenario_*.yaml` |
| 可视化后端 | `app.py`（`GET /api/run` 返回真实运行结果） |
| 可视化前端 | `stage_demo.html`（五阶段演示页，读 /api/run） |

## 10. 给 AI 助手的硬性要求

1. **先读再改**：改任何阶段/模型，先读 `core/models.py` 对应类 + 该阶段 `stages/*.py` 的实现，不要凭常识猜字段。
2. **不要编造业务规则**：规则 ID、指标 ID、阈值一律来自 `config/rules/*.yaml` 和 `evolve/metric_ids.py`，不要自造 `R-07` 这类。
3. **保持 Mock 边界**：不要为了让"看起来对"而伪造真实评测能力；Mock 的东西必须带 `is_mock`/`MOCK` 标记。
4. **确定性优先**：能在确定性代码里算的，不要塞给 LLM；LLM 只做规划/归因这类需要推理的。
5. **改完必须跑测试**：`pytest tests/` 全绿才算完成；涉及分层改动跑 `lint-imports`。
6. **不擅自裁决待确认项**：代码里标 `[OPEN]`/`待确认`/`TODO` 的设计口径，先问，不要自己拍板。
7. **`docs/evolve/` 是本地私有文档，被 gitignore，不进任何提交/打包/远端。**
8. **需要设计细节时读 `docs/evolve/README_文档索引.md`**：那里有 31 份正文文档的「场景→该读哪份」导航。按需只读 1-2 份，不要全读；文档与代码冲突时以代码为准，并指出文档过时。

## 11. 已知未完成（改代码时注意别踩）

- 真实探针适配器：`adapters/generic_http.py` 文件存在但只是空占位（docstring 写「规划中，尚未实现」），只有契约无传输实现。探针层没有真正的 HTTP 调用。
- `EvidenceStore` / `RecipeStore` / `AttributionStore`——证据、计划、归因的落库未做（`evidence` 表设计已在 docs/evolve/数据库设计修订.md，缺写入）。
- 行动阶段是同步工具，评测侧实际是「创建→轮询→取结果」的异步模型，未改造。
- conformance L1 协议测试 15 条全 skip。

## 12. 定位提示（减少误判）

- `RoundRecord` 定义在 `src/openkb_eval/evolve/context.py`（不在 `core/models.py`），动多轮逻辑前读该处确认字段。
- `RoundRecord` / `PerceptionOutcome` 等不在 `core/models.py.__all__`，以实际定义位置为准。
- 设计口径（docs/evolve/设计方案_v3.3）与实现口径（代码/本文件）不完全一致：perception_key 格式、signals_replan 由 Runner 裁决、RoundRecord、to_code()、M1-xx/EX-xxx 编号这些都只存在于实现侧，v3.3 用 D-xx 编号体系。**冲突时以代码为准，并告知用户哪份文档过时。**
- `docs/evolve/` 共 32 个 md（31 份正文 + 1 份索引 README_文档索引.md）。
