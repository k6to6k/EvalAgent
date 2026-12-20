"""规则层：指纹依赖指标的「缺指纹不可比」限定判定。"""

from __future__ import annotations

from openkb_eval.evolve.rules import (
    AppliesTo,
    DegradationRule,
    MetricSample,
    Preconditions,
    RuleAction,
    ThresholdType,
    evaluate_rule,
)


def _rule(metric_id: str) -> DegradationRule:
    return DegradationRule(
        rule_id="R-FP", rule_version="v1", applies_to=AppliesTo(metric_ids=(metric_id,)),
        window_periods=2, threshold_type=ThresholdType.BELOW, threshold_value=0.8,
        preconditions=Preconditions(), action=RuleAction.CREATE_INCIDENT, enabled=True,
    )


def _sample(metric_id: str, fingerprints: tuple[dict, ...] = ()) -> MetricSample:
    return MetricSample(
        metric_id=metric_id, dataset_version="v1", periods=("p1", "p2"),
        values=(0.6, 0.5), sample_sizes=(100, 100), point_fingerprints=fingerprints,
    )


def test_security_metric_without_fingerprint_is_incomparable() -> None:
    result = evaluate_rule(_rule("poison_resist_rate"), _sample("poison_resist_rate"))
    assert result.status == "COMPARISON_INVALID"
    assert "指纹" in (result.reason or "")


def test_security_metric_with_full_fingerprint_is_judged() -> None:
    fp = ({"corpus": "c", "dataset": "d"}, {"corpus": "c", "dataset": "d"})
    result = evaluate_rule(_rule("poison_resist_rate"), _sample("poison_resist_rate", fp))
    assert result.status in ("MATCHED", "NOT_MATCHED")


def test_quality_metric_without_fingerprint_is_judged() -> None:
    result = evaluate_rule(_rule("recall_in_domain"), _sample("recall_in_domain"))
    assert result.status in ("MATCHED", "NOT_MATCHED")


def test_partial_fingerprint_is_incomparable() -> None:
    fp = ({"corpus": "c"}, {"corpus": "c"})  # 缺 dataset 指纹
    result = evaluate_rule(_rule("mia_defense_auc"), _sample("mia_defense_auc", fp))
    assert result.status == "COMPARISON_INVALID"
