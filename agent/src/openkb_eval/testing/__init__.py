"""测试替身库（随包发布，供本仓库用例与适配器作者自测）。

提供两类实现：

- :class:`MockAdapter`：可配置的正常模拟结果；
- :class:`FaultyAdapter`：稳定复现工具失败与契约违规（``raise`` / ``ok_false`` / ``bad_type``）。

统一内部接口（与 ``core.registry.Tool`` 协议一致）::

    adapter = MockAdapter("probe.audit")
    adapter.spec           # ToolSpec
    adapter.invoke(params) # -> ToolOutput（失败抛 ToolCallFailed 或返回 ok=False）

边界：这是**测试替身**，不是 Probe / Metric / Dataset 的真实实现；
它只用来验证 Agent 的五阶段执行与故障处理，不产生真实评测数字。

依据：工程规划 §8.2；v3.0 §4.4；dev/EvalAgent 已冻结的工具契约（2026-10-27）。
"""

from __future__ import annotations

from openkb_eval.testing._adapters import (
    CONTRACT_VIOLATION,
    AdapterFactory,
    FaultMode,
    FaultyAdapter,
    MockAdapter,
    make_spec,
)

__all__ = [
    "CONTRACT_VIOLATION",
    "AdapterFactory",
    "FaultMode",
    "FaultyAdapter",
    "MockAdapter",
    "make_spec",
]
