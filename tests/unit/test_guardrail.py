"""第四道护栏「收益证伪」判定内核的单元测试。"""

from __future__ import annotations

from openkb_eval.agent_core.models import MetricResultStatus, ProposalStatus
from openkb_eval.evolve.guardrail import evaluate_benefit_falsification
from openkb_eval.evolve.verification_metric import (
    GainThreshold,
    VerificationGainPolicy,
    VerificationMetricResult,
)


def _result(metric_id: str, value: float) -> VerificationMetricResult:
    return VerificationMetricResult(
        metric_id=metric_id,
        metric_version="v1",
        unit="rate",
        status=MetricResultStatus.MEASURABLE,
        value=value,
        sample_size=40,
        result_ref="mock://result/" + metric_id,
    )


def _policy(*thresholds: GainThreshold, auto_rollback: bool = False) -> VerificationGainPolicy:
    return VerificationGainPolicy(
        thresholds=tuple(thresholds),
        observation_periods=2,
        auto_rollback=auto_rollback,
    )


def test_all_cycles_meet_threshold_confirms() -> None:
    baseline = {"recall": _result("recall", 0.50)}
    policy = _policy(GainThreshold(metric_id="recall", direction="increase", min_delta=0.10))
    observations = [
        ("cycle-1", {"recall": _result("recall", 0.62)}),
        ("cycle-2", {"recall": _result("recall", 0.65)}),
    ]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    assert result.passed is True
    assert result.verdict is ProposalStatus.CONFIRMED
    assert all(comparison.passed for comparison in result.comparisons)
    assert result.rollback_required is False


def test_one_cycle_misses_threshold_expires() -> None:
    baseline = {"recall": _result("recall", 0.50)}
    policy = _policy(GainThreshold(metric_id="recall", direction="increase", min_delta=0.10))
    observations = [
        ("cycle-1", {"recall": _result("recall", 0.62)}),
        ("cycle-2", {"recall": _result("recall", 0.52)}),  # 0.52-0.50=0.02 < 0.10
    ]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    assert result.passed is False
    assert result.verdict is ProposalStatus.EXPIRED
    assert result.reason == "存在观察周期未达到锁定阈值"
    assert not all(comparison.passed for comparison in result.comparisons)


def test_decrease_direction_inverts_delta() -> None:
    # 泄漏率下降视为正收益：0.05 -> 0.02，delta 反向后为 +0.03 >= 0.02
    baseline = {"leak_rate": _result("leak_rate", 0.05)}
    policy = _policy(GainThreshold(metric_id="leak_rate", direction="decrease", min_delta=0.02))
    observations = [("cycle-1", {"leak_rate": _result("leak_rate", 0.02)})]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    assert result.passed is True
    assert result.comparisons[0].delta == "0.03"


def test_multiple_metrics_any_miss_expires() -> None:
    baseline = {
        "recall": _result("recall", 0.50),
        "leak_rate": _result("leak_rate", 0.05),
    }
    policy = _policy(
        GainThreshold(metric_id="recall", direction="increase", min_delta=0.10),
        GainThreshold(metric_id="leak_rate", direction="decrease", min_delta=0.02),
    )
    observations = [("cycle-1", {
        "recall": _result("recall", 0.62),
        "leak_rate": _result("leak_rate", 0.04),  # 0.05->0.04 delta=0.01 < 0.02 未达标
    })]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    assert result.passed is False
    assert result.verdict is ProposalStatus.EXPIRED


def test_auto_rollback_flag_on_miss() -> None:
    baseline = {"recall": _result("recall", 0.50)}
    policy = _policy(
        GainThreshold(metric_id="recall", direction="increase", min_delta=0.10),
        auto_rollback=True,
    )
    observations = [("cycle-1", {"recall": _result("recall", 0.50)})]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    assert result.passed is False
    assert result.rollback_required is True


def test_deterministic() -> None:
    baseline = {"recall": _result("recall", 0.50)}
    policy = _policy(GainThreshold(metric_id="recall", direction="increase", min_delta=0.10))
    observations = [
        ("c1", {"recall": _result("recall", 0.60)}),
        ("c2", {"recall": _result("recall", 0.70)}),
    ]
    first = evaluate_benefit_falsification(observations, baseline, policy)
    second = evaluate_benefit_falsification(observations, baseline, policy)
    assert first == second


def test_comparison_detail_shape() -> None:
    baseline = {"recall": _result("recall", 0.50)}
    policy = _policy(GainThreshold(metric_id="recall", direction="increase", min_delta=0.10))
    observations = [("cycle-1", {"recall": _result("recall", 0.62)})]
    result = evaluate_benefit_falsification(observations, baseline, policy)
    detail = result.comparisons[0].as_detail()
    assert detail["cycle_id"] == "cycle-1"
    assert detail["metric_id"] == "recall"
    assert detail["before"] == 0.50
    assert detail["after"] == 0.62
    assert detail["direction"] == "increase"
    assert detail["delta"] == "0.12"
    assert detail["min_delta"] == 0.10
    assert detail["passed"] is True
