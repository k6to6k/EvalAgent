# ADR-0001:五层架构与依赖铁律

- 状态:已接受（约束由 `pyproject.toml` 的 `[tool.importlinter]` 实施）
- 日期:2026-10-26（2026-10-27 更新:引用依据与实施方式）
- 依据:《OpenKB-Eval_Python开源工程规划》§2.1（目录）/ §3.1（分层与依赖方向）/ §3.2（指标不认适配器）
  ；《EvalAgent 设计方案 v3.0》§8（工程契约）
  ；原引用《项目目录结构设计说明》在仓库内不存在，已不在本 ADR 中使用（见 README「文档与设计依据说明」）

## 背景

评测引擎须与数据集解耦、适配器可插拔(同一份数据集换不同被测系统复用);
核心指标必须确定性判分(LLM 不参与分数计算)。

## 决策

五层单向依赖,目录即分层:

cli -> engine/report/evolve/judge -> metrics/datasets/core -> probes -> adapters

三条铁律(CI import-linter 强制,红灯禁止合入):

1. metrics/ 禁止 import adapters/ 与 judge/——否则新增被测系统就要改指标代码
2. adapters/ 只认 probes/ 契约,不得反向依赖
3. engine/ 是唯一装配点,其余模块不横向 import

实施方式(import-linter 2.x):
- 铁律 1/2/3 各用一条 `forbidden` 合约显式声明；
- 纵向方向用一条 `layers` 合约表达（layers 合约不允许同层横向依赖，故不能替代前三条）。
- 本地与 CI 统一执行 `lint-imports`，配置在本仓库 `pyproject.toml` 中单一维护。

## 后果

- 指标签名只认 probes/ 抽象类型(list[Chunk] 与 Case),不知道数据从哪来
- LLM 裁判物理隔离(judge/),报告分列「确定性/裁判参与」
- 目录重命名视为架构变更,走 major 决策
