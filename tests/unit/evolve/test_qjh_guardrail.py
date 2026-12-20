"""收益证伪内核：确定性、方向、多周期与未达标处置。"""
from __future__ import annotations

from openkb_eval.agent_core.models import MetricResultStatus, ProposalStatus
from openkb_eval.evolve.guardrail import evaluate_benefit_falsification
from openkb_eval.evolve.verification_metric import (
    GainThreshold,
    VerificationGainPolicy,
    VerificationMetricResult,
)


def _metric(metric_id: str, value: float) -> VerificationMetricResult:
    return VerificationMetricResult(
        metric_id=metric_id, metric_version="reg:1", unit="ratio",
        status=MetricResultStatus.MEASURABLE, value=value, sample_size=200,
        result_ref=f"metric:{metric_id}",
    )


POLICY = VerificationGainPolicy(
    thresholds=(
        GainThreshold(metric_id="recall_cross_domain", direction="increase", min_delta=0.05),
        GainThreshold(metric_id="acl_violation_rate", direction="decrease", min_delta=0.02),
    ),
    observation_periods=2,
    on_gain_missed="mark_ineffective",
    auto_rollback=False,
)

BASELINE = {
    "recall_cross_domain": _metric("recall_cross_domain", 0.6),
    "acl_violation_rate": _metric("acl_violation_rate", 0.05),
}


def test_all_periods_pass_confirms_without_rollback():
    result = evaluate_benefit_falsification(
        [("c1", {"recall_cross_domain": _metric("recall_cross_domain", 0.66),
                 "acl_violation_rate": _metric("acl_violation_rate", 0.02)}),
         ("c2", {"recall_cross_domain": _metric("recall_cross_domain", 0.70),
                 "acl_violation_rate": _metric("acl_violation_rate", 0.01)})],
        BASELINE, POLICY,
    )
    assert result.passed and result.verdict is ProposalStatus.CONFIRMED
    assert len(result.comparisons) == 4
    assert result.rollback_required is False


def test_one_period_miss_expires_and_marks_rollback_flag():
    policy = VerificationGainPolicy(
        thresholds=POLICY.thresholds, observation_periods=2,
        on_gain_missed="mark_ineffective", auto_rollback=True,
    )
    result = evaluate_benefit_falsification(
        [("c1", {"recall_cross_domain": _metric("recall_cross_domain", 0.66),
                 "acl_violation_rate": _metric("acl_violation_rate", 0.02)}),
         ("c2", {"recall_cross_domain": _metric("recall_cross_domain", 0.61),
                 "acl_violation_rate": _metric("acl_violation_rate", 0.01)})],
        BASELINE, policy,
    )
    assert not result.passed and result.verdict is ProposalStatus.EXPIRED
    assert result.rollback_required is True
    failed = [item for item in result.comparisons if not item.passed]
    assert [item.cycle_id for item in failed] == ["c2"]
    assert failed[0].as_detail()["delta"] == "0.01"


def test_decrease_direction_treats_drop_as_gain():
    result = evaluate_benefit_falsification(
        [("c1", {"recall_cross_domain": _metric("recall_cross_domain", 0.70),
                 "acl_violation_rate": _metric("acl_violation_rate", 0.02)})],
        BASELINE, POLICY,
    )
    decrease = next(item for item in result.comparisons if item.metric_id == "acl_violation_rate")
    assert decrease.delta == "0.03" and decrease.passed


def test_result_is_deterministic_for_same_input():
    data = [("c1", {"recall_cross_domain": _metric("recall_cross_domain", 0.66),
                    "acl_violation_rate": _metric("acl_violation_rate", 0.02)})]
    first = evaluate_benefit_falsification(data, BASELINE, POLICY)
    second = evaluate_benefit_falsification(data, BASELINE, POLICY)
    assert first == second
