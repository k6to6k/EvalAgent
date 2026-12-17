# ADR-0001：五层架构与单向依赖

- 状态：已接受
- 日期：2026-10-26
- 依据：《OpenKB-Eval_Python开源工程规划》§3.1 / §3.2 / §9.2、《知识库自我测评体系设计方案》§2《CODE_STYLE》QC-06

## 背景

工程从"纯文档仓、零代码"起步。第一批代码最大的风险不是功能没做完，而是**架构设计与现实打架**：如果指标引擎里写了 `import RAGFlowAdapter`，那么每接一个被测系统就得改指标代码，"适配器可插拔""同一数据集可复用"两条主张当场失效。

架构约束如果只写在文档里，评审靠记忆，三个月后必然漂移。所以要把它变成**机器可验证的事实**。

## 决策

采用五层架构，依赖严格单向，**上层依赖下层，下层不知道上层存在**：

```
CLI 层      cli/                       命令解析、输出渲染
应用层      engine/ report/ evolve/    编排、调度、报告、进化闭环
领域层      metrics/ datasets/ core/   指标计算、数据集校验、领域模型
契约层      probes/                    探针协议、能力协商、错误码（冻结）
适配层      adapters/                  具体被测系统对接（插件）
```

三条硬约束：

1. `metrics/` **不得** import `adapters/`——指标只认 `probes/` 的抽象类型；
2. `engine/` 是**唯一装配点**，负责把适配器与指标连起来；
3. `adapters/` 只能 import `probes/`，不得反向依赖上层。

### 为什么指标引擎不认具体适配器

指标函数只接收 `list[Chunk]` 与 `Case`，**不知道 Chunk 从哪来**。这样新增一个被测系统不需要动指标代码，指标的正确性也不会随适配器变化。

### 为什么 `probes/` 最不该变

它对应已冻结的《适配器协议规范》。约束落地方式：

| 约束 | 落地 |
|---|---|
| 签名只增不破 | `probes/types.py` 为 dataclass，新字段一律 `Optional` + 默认值 |
| `chunk_id` 可选 | 类型标 `str \| None = None`，**任何指标代码不得读取该字段** |
| `doc_id` 文档级 | 类型注释明确，判分只按 `doc_id` 去重 |
| 错误码三段位 | `probes/errors.py` 按 1xxx / 2xxx / 3xxx 分段，与协议 §2.2 逐条对齐 |

## 执行方式

`pyproject.toml` 的 `[tool.importlinter]` 声明 forbid 契约，CI 运行 `lint-imports`：

- `metrics` / `datasets` / `core` 不得 import `adapters` / `engine` / `cli`；
- `metrics` 不得 import `adapters`；
- `metrics` 不得 import `judge`（保护"核心指标确定性判分"主张）；
- `adapters` 不得 import `metrics` / `engine` / `report` / `evolve`。

## 后果

- **正面**：架构约束成为 CI 事实，不靠评审记忆；适配器与指标可独立演进。
- **负面**：跨层临时取数需要经过 `engine` 装配，写起来比直接 import 麻烦。这是有意的摩擦——它逼着把耦合点放进唯一装配点。
- **例外**：`testing/` 可 import 任意层，因为它是测试替身而非生产链路。
