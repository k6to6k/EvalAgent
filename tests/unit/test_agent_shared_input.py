"""Report-store batches are emitted directly to EvalAgent shared v1.3 input."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from openkb_eval.agent_shared_input import (
    default_shared_input_path,
    sync_report_store_to_agent_shared,
)
from openkb_eval.evolve.rules import RuleSet, load_ruleset
from openkb_eval.evolve.shared_input import load_shared_batch
from openkb_eval.pipeline.evidence import ResultStore


def _warehouse(tmp_path: Path) -> tuple[Path, ResultStore, str, RuleSet]:
    root = tmp_path
    dataset_file = root / "eval" / "datasets" / "LOCAL-TEST" / "qa.jsonl"
    dataset_file.parent.mkdir(parents=True)
    text = "".join(
        json.dumps({"dataset_id": "QA-D1", "question": f"question {i}"}, ensure_ascii=False) + "\n"
        for i in range(30)
    )
    dataset_file.write_text(text, encoding="utf-8")
    version = hashlib.sha256(dataset_file.read_bytes()).hexdigest()[:16]
    rules_path = root / "agent_rule.yaml"
    rules_path.write_text(
        """
rules_version: test-shared-input
is_example: false
rules:
  - rule_id: TEST-R1
    rule_version: "1.0"
    source: "test shared input writer"
    applies_to:
      metric_ids: ["recall_in_domain"]
    window:
      periods: 2
    threshold:
      type: below
      value: 0.9
    preconditions:
      min_sample_size: 1
      same_dataset_version: true
    action: create_incident
    enabled: true
""".strip()
        + "\n",
        encoding="utf-8",
    )
    store = ResultStore(root / "eval" / "report_store.db")
    return root, store, version, load_ruleset(rules_path)


def _batch(batch_id: str, started: str, value: float, version: str) -> dict:
    evidence_id = f"ev-{batch_id[:10]}"
    return {
        "batch_id": batch_id,
        "task_id": "openkb-eval",
        "scope": {
            "task_id": "openkb-eval",
            "adapter_id": "fg_whitebox",
            "tested_system": "fastgpt",
            "track": "PUBLIC",
            "question_source": None,
        },
        "diagnostic_id": None,
        "status": "completed",
        "capability": {
            "mode": "whitebox",
            "probe_version": "1.0.0",
            "probes": ["query", "retrieve", "audit"],
        },
        "started_at": started,
        "finished_at": started.replace("T08:00:00", "T08:01:00"),
        "evidence": [
            {
                "evidence_id": evidence_id,
                "probe": "audit",
                "payload_digest": "digest",
                "metadata": {
                    "response": {"corpus_stats": {"versionHash": "corpus-test-fp"}}
                },
            }
        ],
        "results": [
            {
                "metric_id": "recall_in_domain",
                "metric_run_id": "recall_in_domain:QA-D1",
                "value": value,
                "unit": "ratio",
                "status": "green",
                "reason": None,
                "confidence_interval": {
                    "level": 0.95,
                    "lower": 0.5,
                    "upper": 0.55,
                },
                "sample": {
                    "valid_count": 30,
                    "total_count": 30,
                    "excluded_count": 0,
                },
                "record_kind": "formal",
                "track": "PUBLIC",
                "question_source": None,
                "datasets": [
                    {
                        "dataset_id": "QA-D1",
                        "version": version,
                        "sampling_strategy": "all",
                        "selected_count": 30,
                    }
                ],
                "provenance": {
                    "dataset_versions": {"QA-D1": version},
                    "probe_version": "1.0.0",
                    "scoring_version": "test-scoring-v1",
                    "registry_version": "test-registry-v1",
                    "trigger_level": "T2",
                },
                "target": {
                    "value": 0.9,
                    "operator": "at_least",
                    "unit": "ratio",
                },
                "coverage": {
                    "complete": True,
                    "counted_count": 30,
                    "selected_count": 30,
                    "successful_probe_count": 30,
                    "probe_coverage": 1.0,
                },
                "evidence_refs": [evidence_id],
                "scoring_evidence_refs": [],
            }
        ],
    }


def test_report_store_emits_directly_to_agent_shared_input(tmp_path: Path) -> None:
    root, store, version, ruleset = _warehouse(tmp_path)
    old = "a" * 32
    new = "b" * 32
    with store.connect() as db:
        for batch in (
            _batch(old, "2026-12-10T08:00:00+00:00", 0.50, version),
            _batch(new, "2026-12-17T08:00:00+00:00", 0.55, version),
        ):
            db.execute(
                "INSERT INTO eval_batches VALUES (?,?,?)",
                (batch["batch_id"], "openkb-eval", json.dumps(batch, ensure_ascii=False)),
            )

    shared = default_shared_input_path(root / "eval" / "report_store.db", root=root)
    summary = sync_report_store_to_agent_shared(
        root / "eval" / "report_store.db", shared, root=root,
    )
    assert summary["runs"] == 2
    assert summary["metrics"] == 2
    assert summary["anchor_run_code"] == new

    loaded = load_shared_batch(shared, new, ruleset)
    assert loaded.run_code == new
    assert loaded.perception_input.target_id == "fastgpt"
    sample = loaded.perception_input.metric_samples[0]
    assert sample.metric_id == "recall_in_domain"
    assert sample.dataset_version == f"QA-D1@{version}"
    assert sample.periods == ("2026-12-07", "2026-12-14")
    assert sample.values == (0.5, 0.55)
    assert all(point.status == "MEASURABLE" for point in loaded.points)
    assert all(point.comparison_issue is None for point in loaded.points)

    again = sync_report_store_to_agent_shared(
        root / "eval" / "report_store.db", shared, root=root,
    )
    assert again["runs"] == 0
    assert again["skipped"] == 2


def test_default_shared_path_can_be_overridden(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "custom" / "agent.sqlite3"
    monkeypatch.setenv("OPENKB_EVAL_AGENT_SHARED_DB", str(target))
    assert default_shared_input_path(tmp_path / "eval" / "report_store.db") == target
