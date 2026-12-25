# ADR-0002:EvalAgent 内核在五层中的落位与 llm/judge 职责边界

- 状态:部分接受（落位已接受；`judge/` 与 `evolve/llm/` 边界 **待确认**）
- 日期:2026-10-27
- 依据:《EvalAgent 设计方案 v3.0》§8.1.6（JudgeVerdict）、§2.1（阶段与 LLM 参与）、§8.4.3（错误类别）；
  《Python 开源工程规划》§3.1（五层）

## 背景

`feat/sec-schema` 给出五层目录与 `evolve/ guardrail` 占位；
`dev/EvalAgent` 给出可运行的 EvalAgent 五阶段内核（含 `evolve/llm/`、`evolve/tools/`、
`evolve/stages/`、`core/registry.py`、`core/persistence.py`）。两者同名文件冲突，需要按职责决定保留方。

## 决策

1. **目录以五层为准**：`evolve/` 属应用层，Agent 内核全部落在此层。
2. **同名冲突一律以真实实现为准**：`core/models.py`、`core/errors.py`、`core/registry.py`、
   `evolve/loop.py` 等用 dev 实现覆盖骨架占位；骨架中 dev 未覆盖的文件（如 `evolve/guardrail.py`）
   保留为占位，由 `evolve/stages/evolution.py` 承担护栏职责。
3. **数据契约下沉 core**：`ToolOutput`、`ProbeErrorCode`、`CONTRACT_VIOLATION` 放 `core/tool_result.py`，
   注册表（core）与执行器（evolve）共用，避免 core→evolve 反向依赖。
4. **测试替身独立成包**：`openkb_eval.testing` 随包发布 `MockAdapter` / `FaultyAdapter`，
   不与 `evolve/tools/mock_tools.py`（Demo 用固定场景工具）混用。
5. **LLM 编排与评判分离（待确认部分）**：
   - `evolve/llm/` 是 **Agent 编排侧的模型调用能力**（规划/归因阶段的 `LLMClient` 协议），属应用层；
   - `judge/` 是 **指标执行链路的裁判判定**（v3.0 §8.1.6 `JudgeVerdict`：PASS/FAIL/UNCERTAIN + 分数，
     正式分数与聚合仍由 Metric 确定性代码负责），属应用层但服务于 `metrics/` 链路；
   - 目前 `evolve/llm/` 只有 Mock 客户端，`judge/` 只有占位，**两条职责不交叉**，因此本轮不做合并；
   - `metrics/qa.py` 中「faithfulness 归 judge 类」与 `judge/__init__.py` 的说明一致，但 v3.0
     未逐条给出 faithfulness 的归属表，**归属结论待负责人确认**（不擅自裁定）。

## 后果

- Agent 运行不依赖 `metrics/` / `probes/`，符合「诚实的不完整」：无真实探针时标 Mock；
- 引入真实 LLM 时实现 `evolve.llm.base.LLMClient`；引入真实裁判时实现 `judge/client.py`，
  两者共享的「模型调用传输层」是否需要抽象待确认（见融合报告「未解决事项」）。
