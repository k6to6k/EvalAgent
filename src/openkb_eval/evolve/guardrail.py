"""四道安全护栏的确定性内核。

四道护栏分别落在：

1. 人在回路 —— 提案必须人工批准才生效：``proposal_lifecycle.ProposalLifecycleService.record_approval``
2. 可回滚 —— 撤销与复测：``proposal_lifecycle.register_rollback_request`` + ``evolution_runtime``
3. 决策留痕 —— 前后对比与理由保存到提案生命周期事件
4. 收益证伪 —— 本模块的 :func:`evaluate_benefit_falsification`

收益判定是纯函数、确定性的：同一份基线、观测与策略输入输出完全一致，不依赖时钟、
随机源或外部服务，便于单元测试与审计复现。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from openkb_eval.agent_core.models import ProposalStatus
from openkb_eval.evolve.verification_metric import (
    VerificationGainPolicy,
    VerificationMetricResult,
)

#: 收益未达标时的处置方式（与 ``VerificationGainPolicy.on_gain_missed`` 对齐）。
_GAIN_MISSED_STATUS: dict[str, ProposalStatus] = {"mark_ineffective": ProposalStatus.EXPIRED}


@dataclass(frozen=True)
class GainComparison:
    """一个观察周期内一个锁定指标的收益对比。"""

    cycle_id: str
    metric_id: str
    before: float | None
    after: float | None
    direction: str
    delta: str
    min_delta: float
    passed: bool

    def as_detail(self) -> dict[str, object]:
        """转为可落库 / 可审计的字典。"""
        return {
            "cycle_id": self.cycle_id,
            "metric_id": self.metric_id,
            "before": self.before,
            "after": self.after,
            "direction": self.direction,
            "delta": self.delta,
            "min_delta": self.min_delta,
            "passed": self.passed,
        }


@dataclass(frozen=True)
class BenefitFalsification:
    """收益证伪判定结果。"""

    passed: bool
    verdict: ProposalStatus
    reason: str
    comparisons: tuple[GainComparison, ...]
    rollback_required: bool


def evaluate_benefit_falsification(
    observations: Sequence[tuple[str, Mapping[str, VerificationMetricResult]]],
    baseline: Mapping[str, VerificationMetricResult],
    policy: VerificationGainPolicy,
) -> BenefitFalsification:
    """逐周期、逐指标判定收益；任一未达 ``min_delta`` 即证伪。

    ``delta = after - before``；``direction="decrease"`` 时取反（泄漏率、误拒率等
    下降视为正收益）。未达标按 ``on_gain_missed`` 给出终态（默认 ``EXPIRED``），
    仅当 ``auto_rollback`` 为真才要求回滚，策略层不自行发起撤销。
    """
    comparisons: list[GainComparison] = []
    for cycle_id, measured in observations:
        for threshold in policy.thresholds:
            metric_id = threshold.metric_id
            before = baseline[metric_id].value
            after = measured[metric_id].value
            delta = Decimal(str(after)) - Decimal(str(before))
            if threshold.direction == "decrease":
                delta = -delta
            passed = delta >= Decimal(str(threshold.min_delta))
            comparisons.append(
                GainComparison(
                    cycle_id=cycle_id,
                    metric_id=metric_id,
                    before=before,
                    after=after,
                    direction=threshold.direction,
                    delta=str(delta),
                    min_delta=threshold.min_delta,
                    passed=passed,
                )
            )
    passed = all(comparison.passed for comparison in comparisons)
    verdict = ProposalStatus.CONFIRMED if passed else _GAIN_MISSED_STATUS[policy.on_gain_missed]
    reason = "所有观察周期已达到锁定阈值" if passed else "存在观察周期未达到锁定阈值"
    return BenefitFalsification(
        passed=passed,
        verdict=verdict,
        reason=reason,
        comparisons=tuple(comparisons),
        rollback_required=not passed and policy.auto_rollback,
    )


__all__ = [
    "BenefitFalsification",
    "GainComparison",
    "evaluate_benefit_falsification",
]
