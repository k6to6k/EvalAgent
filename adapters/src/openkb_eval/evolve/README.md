# EvalAgent（OpenKB-Eval L4 诊断层）

指标劣化时自动立案取证、给出根因与待审批改进提案的五阶段诊断智能体（感知 → 规划 → 行动 → 归因 → 进化）。

> **当前是 0.1.0 骨架期**：本模块是唯一真实实现的业务包，LLM 与工具均为 Mock（运行记录带 `mock_boundary`）。
> 所有输出不代表真实知识库的评测结论。实现细节与设计方案逐项对照见 [EvalAgent 代码实现详解](../../../docs/evolve/EvalAgent代码实现详解.md)。

## 目录

- [项目做什么](#项目做什么)
- [为什么需要它](#为什么需要它)
- [核心设计原则](#核心设计原则)
- [架构与仓库结构](#架构与仓库结构)
- [快速开始](#快速开始)
- [当前状态](#-当前状态)
- [文档导航](#文档导航)
- [常见问题](#常见问题)
- [贡献](#贡献)
- [许可证](#许可证)

---

## 项目做什么

EvalAgent 做四件事，按顺序发生在一次诊断运行里：

| 环节 | 干什么 | 谁执行 | 产物 |
|---|---|---|---|
| ① 感知 | 读指标序列，对比已生效的劣化规则，判断是否立案 | 确定性代码 | `Incident` |
| ② 规划 | 根据事件生成取证计划，再由校验器判定合法性 | LLM + 确定性校验 | `EvalRecipe` |
| ③ 行动 | 按计划调用工具取证，记录每步状态与证据 | 确定性执行链 | `ActionReport` + `EvidenceRef` |
| ④ 归因 | 基于证据推断根因，区分事实 / 假设 / 反证 / 缺口 | LLM + 确定性校验 | `Attribution` + `ChangeProposal[]` |
| ⑤ 进化 | 校验提案并送审，不执行任何变更 | HITL | `PENDING` 提案 |

一句话概括当前实现：**一条可完整跑通的五阶段闭环，输入是模拟数据，输出是一份带 Mock 标记的运行记录与一份停在 `PENDING` 的提案。**

## 为什么需要它

| 痛点 | EvalAgent 的处理 |
|---|---|
| 指标跌了但没人知道为什么 | 自动按事件立案，生成取证计划而不是固定查一遍 |
| LLM 直接改分数 / 改配置 / 绕过审批 | 分数由 Metric 算、计划由代码校验、提案停在 `PENDING` |
| 依赖能力不支持时被当成"没发现问题" | 不支持、失败、证据不足三种状态分别记录 |
| 根因结论无法复核 | 每条结论必须回指本轮真实存在的证据 ID，引用不存在的证据直接拒绝 |

## 核心设计原则

| 编号 | 原则 | 工程保障 |
|---|---|---|
| R-1 | 确定性内核不由 LLM 改写 | 规则判定、计划校验、准入、状态迁移全在确定性代码里 |
| R-2 | 变更须审批 | `EvolutionStage` 只产出 `PENDING`，无执行通道 |
| R-3 | 不得篡改历史 | 运行记录追加式写入，同一 `run_id` 重复保存直接报错 |
| R-4 | 金标对 Agent 只读 | Agent 不实现题库读取，样本执行归 Dataset |
| R-5 | 只经受控接口访问被测系统 | 仅通过工具调用 Probe，不直连数据库 |
| R-6 | 工具注册 ≠ 获得授权 | 每次调用前经 `ToolRegistry.check_callable()` 准入 |
| R-7 | 运行终态明确区分 | 8 个终态枚举，失败不得折叠为 `COMPLETED` |

## 架构与仓库结构

`evolve/` 是五层架构中的 **L4 诊断层**，只依赖 `core/`，不反向依赖：

```
cli → engine / report / evolve / judge → metrics / datasets / core → probes → adapters
                                        └──── evolve/ 位于应用层，依赖 core/
```

```
src/openkb_eval/
├── core/            # 领域模型、异常层级、工具注册表、运行记录存储       ✅ 真实实现
├── evolve/          # 本模块：五阶段闭环                               ✅ 真实流程 + Mock 依赖
│   ├── loop.py      #   运行主控 EvalAgentRunner（阶段调度、终态收敛）
│   ├── context.py   #   RunContext + BudgetLedger
│   ├── stages/      #   五个阶段实现
│   ├── validator.py #   计划 / 归因 / 提案确定性校验
│   ├── rules.py     #   劣化规则加载、校验、求值（阈值外置，代码无硬编码）
│   ├── runlog.py    #   运行记录构造与落库回读
│   ├── llm/         #   LLMClient 协议 + MockLLMClient
│   └── tools/       #   工具契约 + Mock 工具实现
├── testing/         # 测试替身 MockAdapter / FaultyAdapter                ✅ 真实实现
├── cli/             # 命令行入口                                         ⛔ 占位
├── probes/ adapters/ metrics/ datasets/ engine/ report/ judge/          ⛔ 占位（仅文档字符串）
```

## 快速开始

**环境要求**：Python ≥ 3.10，依赖以 [`pyproject.toml`](../../../pyproject.toml) 为唯一来源。

```bash
# 1. 安装（二选一）
pip install -e ".[dev]"                 # 推荐：含测试、类型检查、预览服务依赖
# 或最轻量：不安装，直接用 PYTHONPATH=src，只需
pip install pydantic pyyaml pytest

# 2. 跑一次 Mock 闭环（退出码 0 表示五阶段完成）
PYTHONPATH=src python -m openkb_eval.evolve.demo

# 3. 跑测试（预期 85 passed）
PYTHONPATH=src python -m pytest -o addopts=""

# 4. 可选：只读预览页
PYTHONPATH=src python app.py            # 默认 http://localhost:8000，可用 FLASK_PORT 覆盖
```

预期输出（节选）：

```
[MOCK-RUN] run_id=RUN-MOCK-0001 terminal_state=COMPLETED
  - PERCEIVING   executor=DETERMINISTIC status=INCIDENT     llm=0 probe=0
  - PLANNING     executor=LLM           status=PLAN_OK      llm=1 probe=0
  - ACTING       executor=DETERMINISTIC status=ACTION_OK    llm=0 probe=2
  - ATTRIBUTING  executor=LLM           status=ATTRIBUTED   llm=1 probe=0
  - EVOLVING     executor=HITL          status=QUEUED        llm=0 probe=0
ChangeProposal: PROP-MOCK-001 status=PENDING risk=MEDIUM（待审批，未执行）
```

改 Mock 数据只需动两个文件：

| 改什么 | 文件 |
|---|---|
| 指标序列、工具返回、LLM 预置输出 | [`fixtures/scenario_cross_domain_recall.yaml`](../../../fixtures/scenario_cross_domain_recall.yaml) |
| 劣化规则与阈值 | [`config/rules/example_rules.yaml`](../../../config/rules/example_rules.yaml) |

Demo 参数、退出码、场景字段、预览页路由的逐项说明见 [代码实现详解 §2、§3](../../../docs/evolve/EvalAgent代码实现详解.md)。

## 🚦 当前状态

| 能力 | 状态 | 说明 |
|---|---|---|
| 五阶段闭环 | ✅ 可运行 | 真实流程，LLM 与工具为 Mock |
| 规则求值 / 计划校验 / 工具准入 / 证据回指 / 提案入队 | ✅ 可运行 | 有单元测试覆盖 |
| 运行记录落库 | ✅ 可运行 | 默认内存库，进程结束即丢 |
| `probe.query` / `probe.rollback` / `probe.capability` | ⛔ 未实现 | 代码中不存在 |
| `metric.read_waterline` / `metric.list_available` / `dataset.list` / `report.generate` | ⛔ 未实现 | — |
| 审批 / 变更执行 / 复测 / 进化档案 | ⛔ 未实现 | 提案停在 `PENDING` |

**因此不能宣称**：已对真实知识库产出指标分数、已与任何探针联调、可用于生产评测。
通过测试只代表 Mock 链路符合当前内部契约。

## 文档导航

| 想了解 | 去哪里 |
|---|---|
| 代码怎么实现、还缺什么 | [EvalAgent 代码实现详解](../../../docs/evolve/EvalAgent代码实现详解.md) |
| 诊断闭环怎么设计 | [EvalAgent 设计方案 v3.0](../../../docs/evolve/OpenKB-Eval_EvalAgent设计方案_v3.0.md) |
| Agent 与 Probe/Metric/Dataset 的接口契约 | [接口契约文档（修订整合版）](../../../docs/evolve/接口契约文档_修订整合版_2026-10-27.md) |
| 整个项目定位与分层铁律 | [工程 README](../../../README.md) |
| 全部文档的分工与权威性约定 | [文档索引](../../../docs/README_文档索引.md) |

## 常见问题

**Demo 输出里有 `llm=2`，是不是调用了真实模型？**
不是。这是 Mock 客户端的调用计数，真实模型调用为 0，由运行记录里的 `mock_boundary.llm=True` 表达。

**为什么跑测试要加 `-o addopts=""`？**
`pyproject.toml` 的 `addopts` 含 `--cov`；未安装 `pytest-cov` 时会因无法识别该参数而退出。加上该选项跳过覆盖率插件即可。

**为什么提案永远是 `PENDING`？**
设计要求 Agent 无直接生效权，审批、实施与复测尚未实现。

**能拿它评我的知识库吗？**
不能。当前只有诊断闭环可运行，真实探针、指标引擎与审批链路均未实现。

## 贡献

本模块改动前请确认：

1. 不绕过 `ToolRegistry.check_callable()` 直接调用工具；
2. 阶段不直接写 `ctx.terminal_state`，终止只通过 `StageOutcome.terminal_state` 表达；
3. 不原地改写上游阶段产物（例如进化阶段写 `ctx.queued_proposals`，不改 `ctx.attribution_output`）；
4. 新增 Mock 工具时同步补 `ToolSpec` 与失败路径测试。

提交前跑全量测试与 CI 门禁（ruff / mypy / pytest / import-linter），命令见 [CONTRIBUTING.md](../../../CONTRIBUTING.md)。

## 许可证

代码采用 [Apache License 2.0](../../../LICENSE)；数据资产见 [LICENSE-DATA.md](../../../LICENSE-DATA.md)。
