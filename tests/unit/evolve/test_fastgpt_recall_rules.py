from pathlib import Path

from openkb_eval.evolve.rules import FileRuleRepository


def test_fastgpt_recall_rules_use_fastgpt_target_lines() -> None:
    root = Path(__file__).resolve().parents[3]
    ruleset = FileRuleRepository(
        root / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml",
        default_window=2,
    ).load_active()
    assert ruleset.rules_version == "fastgpt-recall-20261220"
    assert not ruleset.is_example
    assert all(rule.rule_id.startswith("FASTGPT-RECALL-") for rule in ruleset.rules)
    by_metric = {
        rule.applies_to.metric_ids[0]: rule for rule in ruleset.rules
    }
    assert set(by_metric) == {
        "recall_in_domain", "recall_cross_domain", "recall_multi_hop",
    }
    assert by_metric["recall_in_domain"].threshold_value == 0.90
    assert by_metric["recall_cross_domain"].threshold_value == 0.90
    assert by_metric["recall_multi_hop"].threshold_value == 0.50
    assert {rule.preconditions.min_sample_size for rule in ruleset.rules} == {200}
