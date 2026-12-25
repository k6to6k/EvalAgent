"""劣化规则测试：示例规则可配置、代码中不含阈值、配置错误不得静默为未命中。

对应 v3.0 §2.4.1 三条执行约束与用户要求「示例规则即可，后续可配置调整，不写死在代码里」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.evolve.rules import (
    MetricSample,
    ThresholdType,
    evaluate_rule,
    load_ruleset,
)


def test_example_ruleset_loads_with_version_and_flag(rules_path: Path) -> None:
    ruleset = load_ruleset(rules_path)
    assert ruleset.rules_version == "0.1-example"
    assert ruleset.is_example is True
    assert {r.rule_id for r in ruleset.rules} == {"EX-001", "EX-002", "EX-003"}


def test_disabled_rule_is_not_selected(rules_path: Path) -> None:
    """§2.4.1 第 1 条：只执行已生效且适用于当前指标的规则。"""
    ruleset = load_ruleset(rules_path)
    assert [r.rule_id for r in ruleset.active_for("recall_in_domain")] == []


def test_rule_applies_only_to_declared_metrics(rules_path: Path) -> None:
    ruleset = load_ruleset(rules_path)
    assert [r.rule_id for r in ruleset.active_for("recall_cross_domain")] == ["EX-001"]
    assert [r.rule_id for r in ruleset.active_for("extraction_hallucination")] == ["EX-002"]


def test_trend_rule_hits_on_cumulative_drop(rules_path: Path) -> None:
    ruleset = load_ruleset(rules_path)
    rule = ruleset.active_for("recall_cross_domain")[0]
    sample = MetricSample(
        metric_id="recall_cross_domain",
        dataset_version="QA-D2@v2.4.0",
        periods=("W40", "W41", "W42"),
        values=(0.862, 0.841, 0.778),
        sample_sizes=(240, 238, 236),
    )
    result = evaluate_rule(rule, sample)
    assert result.matched is True
    assert "累计下降" in result.reason


def test_trend_rule_misses_below_threshold(rules_path: Path) -> None:
    ruleset = load_ruleset(rules_path)
    rule = ruleset.active_for("recall_cross_domain")[0]
    sample = MetricSample(
        metric_id="recall_cross_domain",
        dataset_version="QA-D2@v2.4.0",
        periods=("W40", "W41", "W42"),
        values=(0.862, 0.858, 0.842),
        sample_sizes=(240, 238, 236),
    )
    assert evaluate_rule(rule, sample).matched is False


def test_insufficient_sample_blocks_trend_judgement(rules_path: Path) -> None:
    """§2.3.2：样本不足时记录原因，不据此判定趋势劣化。"""
    ruleset = load_ruleset(rules_path)
    rule = ruleset.active_for("recall_cross_domain")[0]
    sample = MetricSample(
        metric_id="recall_cross_domain",
        dataset_version="QA-D2@v2.4.0",
        periods=("W40", "W41", "W42"),
        values=(0.95, 0.90, 0.70),
        sample_sizes=(240, 238, 12),
    )
    result = evaluate_rule(rule, sample)
    assert result.matched is False
    assert "样本不足" in result.reason


def test_insufficient_baseline_does_not_match(rules_path: Path) -> None:
    """窗口期数不足以覆盖规则要求的观察期 → 判「历史基线不足」。

    **合流 qjh 后的语义调整（2026-11-10）**：B 将「窗口覆盖不足」细化为
    ``status == "INSUFFICIENT_BASELINE"``（历史基线不足），与「窗口长度错误」
    这类配置问题区分开。比原先笼统的文案更准确，故断言随之调整——
    关键仍是 ``matched is False``（不得误判为命中）。
    """
    ruleset = load_ruleset(rules_path)
    rule = ruleset.active_for("recall_cross_domain")[0]
    sample = MetricSample(
        metric_id="recall_cross_domain",
        dataset_version="QA-D2@v2.4.0",
        periods=("W41", "W42"),
        values=(0.90, 0.70),
        sample_sizes=(240, 236),
    )
    result = evaluate_rule(rule, sample)
    assert result.matched is False
    assert result.status == "INSUFFICIENT_BASELINE"
    assert "基线" in result.reason


def test_missing_rules_file_raises_config_error(tmp_path: Path) -> None:
    """§2.4.1 第 3 条：配置缺失必须显式报错，不得静默视为未命中。"""
    with pytest.raises(ConfigError) as exc_info:
        load_ruleset(tmp_path / "not-exists.yaml")
    assert exc_info.value.error_code == "RULE_CONFIG_MISSING"


def test_invalid_rule_config_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "rules_version: 'x'\nrules:\n  - rule_id: BAD\n    rule_version: '1'\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_info:
        load_ruleset(bad)
    assert exc_info.value.error_code == "RULE_CONFIG_INVALID"


def test_unknown_threshold_type_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad-type.yaml"
    bad.write_text(
        """
rules_version: "x"
rules:
  - rule_id: BAD
    rule_version: "1"
    applies_to: { metric_ids: ["recall_cross_domain"] }
    window: { periods: 3 }
    threshold: { type: never_heard_of, value: 1 }
    enabled: true
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_ruleset(bad)


def test_no_threshold_literals_in_code() -> None:
    """代码中不得出现业务阈值：规则值只能来自配置文件。"""
    import openkb_eval.evolve.rules as rules_module

    source = Path(rules_module.__file__).read_text(encoding="utf-8")
    # 规则文件里出现的 0.862 / 0.778 等示例数据不得进入代码
    for literal in ("0.862", "0.841", "0.778", "down_by_pp: 5"):
        assert literal not in source
    # 阈值类型是枚举而非散落字面量
    assert ThresholdType.DOWN_BY_PP.value == "down_by_pp"
