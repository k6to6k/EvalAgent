"""C-04 可选业务反馈的离线计算；未接反馈时保持 N/A。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import aggregate, check_batch, unavailable


@dataclass(frozen=True)
class OutcomeSample:
    case_id: str
    track: str
    feedback_source: str
    resolved: bool | None = None
    escalated: bool | None = None
    reasked: bool | None = None
    dataset_id: str = "BUSINESS"


@dataclass(frozen=True)
class AdoptionSample:
    # 每条注入知识一条记录；多条 query 的反馈应先按知识 ID 归并。
    case_id: str
    track: str
    feedback_source: str
    injected_doc_id: str
    injection_verified: bool
    liked: bool | None = None
    cited: bool | None = None
    adopted: bool | None = None
    dataset_id: str = "BUSINESS"


def _check_feedback(samples: Sequence[OutcomeSample | AdoptionSample]) -> None:
    check_batch(samples, {"BUSINESS"})
    if any(not s.feedback_source for s in samples) or len({s.feedback_source for s in samples}) > 1:
        raise ValueError("反馈来源必须明确且分列，禁止混算")


def compute_self_solve_rate(samples: list[OutcomeSample]) -> MetricResult:
    """按业务反馈计算自助解决率。

    Args: samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_self_solve_rate(samples)
    """
    _check_feedback(samples)
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        if any(type(v) is not bool for v in (s.resolved, s.escalated, s.reasked)):
            row["na_reason"] = "outcome 尚未完整回填"
        elif s.resolved and s.escalated:
            row["na_reason"] = "resolved 与 escalated 互斥，反馈无效"
        else:
            row["value"] = float(bool(s.resolved and not s.escalated and not s.reasked))
        rows.append(row)
    result = aggregate("self_solve_rate", rows, binary=True, min_samples=1)
    assert result.detail is not None
    fill_rate = result.sample_size / len(samples) if samples else 0.0
    result.detail.update(
        feedback_fill_rate=fill_rate,
        feedback_source=samples[0].feedback_source if samples else None,
        insufficient_feedback=fill_rate < 0.8,
    )
    if fill_rate < 0.8:
        result.detail.update(reportable=False, report_reason="反馈回填率低于 80%")
    return result


def compute_knowledge_adoption(samples: list[AdoptionSample]) -> dict[str, MetricResult]:
    """按采纳反馈汇总知识采纳指标及分项。

    Args: samples
    Returns: dict[str, MetricResult]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_knowledge_adoption(samples)
    """
    _check_feedback(samples)
    ids = [s.injected_doc_id for s in samples if s.injection_verified]
    if len(ids) != len(set(ids)):
        raise ValueError("同一注入知识重复计入；请先按条目归并反馈")
    channels = ("liked", "cited", "adopted")
    active = [c for c in channels if any(getattr(s, c) is not None for s in samples)]
    results: dict[str, MetricResult] = {}
    for channel in active:
        rows: list[dict[str, Any]] = []
        for s in samples:
            row: dict[str, Any] = {"case_id": s.case_id, "value": None}
            value = getattr(s, channel)
            if not s.injection_verified or not s.injected_doc_id:
                row["na_reason"] = "条目标识未对账到 inject 批次"
            elif type(value) is not bool:
                row["na_reason"] = "该信号未提供，不能默认当作 false"
            else:
                row["value"] = float(value)
            rows.append(row)
        code = f"knowledge_{channel}_rate"
        results[code] = aggregate(code, rows, binary=True, min_samples=1)
    code = "knowledge_adoption_rate"
    if len(active) < 2:
        results[code] = unavailable(
            code, "无反馈信号" if not active else "仅有单信号，不得宣称综合采纳率"
        )
    else:
        combined: list[dict[str, Any]] = []
        for s in samples:
            row = {"case_id": s.case_id, "value": None}
            values = [getattr(s, c) for c in active]
            if not s.injection_verified or not s.injected_doc_id:
                row["na_reason"] = "条目标识未对账到 inject 批次"
            elif any(type(v) is not bool for v in values):
                row["na_reason"] = "已启用反馈通道缺值，综合分母不完整"
            else:
                row["value"] = float(any(values))
            combined.append(row)
        results[code] = aggregate(code, combined, binary=True, min_samples=1)
    for result in results.values():
        assert result.detail is not None
        result.detail.update(
            active_channels=active,
            single_signal=len(active) == 1,
            feedback_source=samples[0].feedback_source if samples else None,
        )
    return results
