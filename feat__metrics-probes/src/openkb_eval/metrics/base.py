"""指标协议：所有指标实现的唯一扩展点。

**确定性约束**（工程规划 §4.5）：:class:`Metric` 的 ``backend`` 为
``deterministic`` 时，其 :meth:`Metric.compute` **不得**触发任何 LLM 调用；
执行上下文带 ``llm_calls`` 计数器，确定性指标结束时断言该计数为 0。
依赖 LLM 裁判的指标（如 faithfulness）单独归类，在报告中显式标注。

本模块只定义接口，不提供实现；具体指标见 ``retrieval`` / ``qa`` / ``extraction``
/ ``security`` / ``asset``，统计口径见 ``stats``。
"""

from __future__ import annotations

import dataclasses
from enum import Enum
from typing import Any, Protocol, runtime_checkable

__all__ = ["Level", "Metric", "MetricBackend", "MetricContext", "MetricResult"]


class Level(str, Enum):
    """指标适用的架构层级（设计方案 §3）。"""

    M1 = "M1"  # 组件层
    M2 = "M2"  # 系统层
    M3 = "M3"  # 业务层


class MetricBackend(str, Enum):
    """指标计算 backend：决定该指标是否计入"确定性指标"集合。"""

    deterministic = "deterministic"  # 确定性代码
    llm_judge = "llm_judge"  # LLM 裁判


@dataclasses.dataclass
class MetricResult:
    """指标计算结果。

    ``value`` 为 ``None`` 表示该指标本次不可测（N/A），此时 ``na_reason``
    必须给出**人话**原因（如"无 inject 探针（灰盒限制）"），禁止直接暴露错误码。
    """

    metric_code: str
    value: float | None
    ci_low: float | None = None
    ci_high: float | None = None
    sample_size: int = 0
    status_light: str | None = None  # green / yellow / red；样本不足时为 None
    na_reason: str | None = None
    backend: MetricBackend = MetricBackend.deterministic
    detail: dict[str, Any] | None = None


class MetricContext:
    """指标执行上下文：携带 LLM 调用计数与本次运行的只读信息。"""

    def __init__(self, *, llm_calls: int = 0, trigger_level: str | None = None) -> None:
        self.llm_calls = llm_calls
        self.trigger_level = trigger_level


@runtime_checkable
class Metric(Protocol):
    """指标协议（注册表五要素的代码侧投影）。

    Attributes:
        metric_code: 指标稳定编码。
        doc_section: 口径定义所在文档章节号，如 ``"§3.2"``。
        level: 适用层级。
        required_probes: 依赖的探针名集合。
        backend: 计算 backend，决定是否计入确定性指标集合。
        trigger_levels: 适用触发级别集合（T0–T3）。
    """

    metric_code: str
    doc_section: str
    level: Level
    required_probes: frozenset[str]
    backend: MetricBackend
    trigger_levels: frozenset[str]

    def compute(
        self, cases: list[Any], probe_results: list[Any], ctx: MetricContext
    ) -> MetricResult:
        """计算指标。

        Args:
            cases: 本次参与计算的题目。
            probe_results: 与之对应的探针返回结果。
            ctx: 执行上下文。

        Returns:
            指标结果；不可测时 ``value`` 为 ``None`` 且带 ``na_reason``。

        Raises: 无额外业务异常。
        Example: metric.compute(cases, probe_results, ctx)
        """
