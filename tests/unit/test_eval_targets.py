"""The latest evaluator loads explicit metric targets into its MetricTarget type."""

from __future__ import annotations

from pathlib import Path

from openkb_eval.eval_targets import load_metric_targets


def test_metric_targets_config_contains_official_lines() -> None:
    root = Path(__file__).resolve().parents[2]
    targets = load_metric_targets(root / "config" / "metric_targets.json")
    assert targets["stale_doc_rate"].operator == "at_most"
    assert targets["stale_doc_rate"].value == 0.05
    assert targets["embedding_consistency"].operator == "at_least"
    assert targets["embedding_consistency"].value == 1.0
    assert targets["recall_in_domain"].value == 0.9
