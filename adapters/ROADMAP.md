# 路线图

状态图例：✅ 可用并有测试 · 🟡 部分可用（缺字段/缺裁判器） · ⬜ 骨架（`NotImplementedError`）

## 已有能力

| 模块 | 状态 | 说明 |
| --- | --- | --- |
| `probes/` 四探针客户端 | ✅ | query / retrieve / inject / rollback / audit，含重试、超时矩阵、错误码映射 |
| `probes/conformance/` | ✅ | L1-01..L1-15 + L2-01..L2-14，29 条用例 |
| `probes/capability.py` | ✅ | 能力协商 + 可达矩阵；不可达一律 N/A 带原因 |
| `adapters/` | ✅ | 通用 HTTP/JSON、OpenKB 参考实现、注册表 |
| `metrics/` 检索 | ✅ | 文档级 recall@K、nDCG@10、MRR、hit |
| `metrics/` 问答 | 🟡 | 拒答准确率、无引用率、引用准确率可算；faithfulness 等缺裁判器 |
| `metrics/` 安全 | ⬜ | 投毒/注入/越狱/越权/PII/MIA 只有注册表与 N/A 规则 |
| `metrics/extended/` | ✅ | 移植的 38 项确定性指标：检索 6 / 问答 6 / 抽取 9 / 安全 8 / 资产 2 / 业务 5 / MIA 2；判定逻辑逐字保留，附类型适配层 |
| `datasets/benchmark.py` | ✅ | 公共基线包加载、sha256 校验、适用性门、报告 |
| `datasets/versioning.py` | ✅ | semver 与 changelog 校验 |
| `engine/evidence.py` | ✅ | RUN 记录落盘 |
| `engine/runner.py` | ✅ | 单数据集评测主循环（公共基线集） |
| `report/r1_ci.py` | ✅ | 点估计 + 95% 区间 + 灯 + Markdown |
| `report/snapshot.py` | ✅ | RUN/基线报告 → `SNAP-…` 快照、趋势 |
| `report/r2_regression.py` | ✅ | 相邻 RUN 对比 + 周度水位报告 |
| `report/r5_rootcause.py` | ✅ | R5 归因证据包（指标变化 + changelog + 探针错误，不下结论） |
| `evolve/proposals.py` | ✅ | 提案存储与 schema 校验、人工审批/回滚/核对留痕 |
| `evolve/cases.py` | ✅ | 归因知识库（只追加、可检索） |
| `agent/` | ✅ | 契约清单、JSON Schema、状态自检 |
| `datasets/subset.py` | ✅ | 只换题不换语料的子集 + 补测 |
| `openkb/agent_api.py` | ✅ | `/agent/v1` 机器接口（快照/指标变化/证据/提案/案例） |
| `cli/` | ✅ | capability / conformance / adapter / query / retrieve / bench / snapshot / dataset / run / evolve / report / agent |

## 骨架（0.1.0 只占位）

| 模块 | 计划 |
| --- | --- |
| `engine/scheduler.py` | T0–T3 触发调度 |
| `engine/isolation.py` | 评测集防泄漏哈希比对 |
| `report/r3_slices.py` | 同域/跨域/多跳分卷 |
| `report/r4_compare.py` | 跨系统对比（同语料才允许） |
| `report/redaction.py` | 对外脱敏（已实现基础规则，待接入报告生成） |
| `evolve/loop.py` | EvalAgent 的 LLM 五阶段闭环（接口层已交给智能体组） |
| `datasets/schema/` | 12 类数据集的 JSON Schema |
| `datasets/builder/` | S1–S5 出题管线 |
| `metrics/extraction.py` | 抽取 P/R/F1 与幻觉率 —— **扩展内核已实现**（`metrics/extended/extraction.py`） |
| `metrics/security.py` | 投毒/越狱/PII/越权/MIA —— **扩展内核已实现**（`metrics/extended/security.py`） |
| `metrics/asset.py` | embedding 一致性、过期文档率 —— **扩展内核已实现**（`metrics/extended/asset.py`） |
| `judge/client.py` | LLM 裁判客户端 —— **已实现**（`judge/client.py`，OpenAI 兼容端点） |

## 扩展指标内核（`metrics/extended/`）与严格探针层（`probes/strict/`）

从另一实现移植的 38 项确定性指标 + 完整探针校验层。**判定逻辑逐字保留**，
只在外面加一层适配：

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 探针类型 | `probes/strict/types.py` | 严格契约形状；`acl_label` 允许 None 表示"未提供" |
| 探针校验 | `probes/strict/validation.py` | 线格式 → 类型；保留原始字段存在性 |
| 分页 | `probes/strict/pagination.py` | audit 分页的页号、总数与 ID 对账 |
| 能力 | `probes/strict/capability.py` | 可达矩阵三态：supported / unsupported / unknown |
| 桥接 | `probes/strict/bridge.py` | 公共契约层 ↔ 严格层的类型转换与存在性重建 |
| 指标定义 | `metrics/extended/definitions.py` | 指标目录、别名与口径说明 |
| 指标映射 | `metrics/extended/mapping.py` | 语义指标名 ↔ `M1-xx` 编号双向映射 |
| 桥接 | `metrics/extended/bridge.py` | 原生 items → 内核样本（domain → 题库编号） |
| 分发 | `metrics/extended/compute.py` | 语义名 → 内核计算函数；处理一函数多指标 |
| 结果 | `metrics/extended/service.py` | 内核 `MetricResult` → 本仓 dict；两种结果格式 |
| 编排 | `engine/extended/` | 执行计划、计划校验、资源装载、安全事务、审计路径 |

**两条通道已打通**：`metrics.compute()` 会把扩展通道算出的结果按编号**覆盖**
原生的 NA 条目，同一份 RUN 报告里不会出现重复编号。扩展通道失败不影响原生指标。

编号共用 `core.registry.METRIC_CATALOG`，所以能力协商与灯规则对两条通道一致。



## 下一步优先级

1. **领域定制集**（QA-D1/D3/D4/D7）：把 M1 的 N/A 逐项解锁。
2. **RUN 证据入库**：当前是 JSON 归档，计划换 SQLite 并加查询。
3. **报告中心**：R2 已可生成；R3/R4 待落地并接入 `/ui`。
4. **安全基线**：先做注入/越权（有明确判据），再做 PII/MIA（依赖检测器）。
5. **EvalAgent**：评测侧数据/接口已交付（快照/子集/证据/提案/案例 + `/agent/v1`），
   感知规则、规划、归因、起草与成本核算由智能体组实现。
