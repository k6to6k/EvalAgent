"""Local v1.3 contract fixtures, not evidence of real degradation."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import PerceptionOutcome
from openkb_eval.evolve.demo import run_demo
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.shared_input import load_shared_batch


def scope(dataset: str, value: float | None, **overrides: object) -> dict:
    return {
        "metric_run_id": f"ndcg:{dataset}", "datasets": [dataset], "track": "PRIVATE",
        "question_source": "SELF_GEN", "unit": "ratio", "record_kind": "formal",
        "status": "green", "value": value, "sample": {"valid_count": 40, "total_count": 50},
        "confidence_interval": {"lower": 0.1, "upper": 0.95},
        "provenance": {"dataset_versions": {dataset: "v1"}, "probe_version": "p1",
                       "scoring_version": "s1", "registry_version": "r1",
                       "fingerprints": {dataset: {"corpus": "C", "dataset": "D"}}},
        **overrides,
    }


@pytest.fixture
def shared(tmp_path: Path):
    path, rules = tmp_path / "db #1.sqlite", tmp_path / "rules.yaml"
    rules.write_text("""
rules_version: test
is_example: false
rules:
  - rule_id: TEST
    rule_version: '1'
    applies_to: {metric_ids: [ndcg]}
    window: {periods: 2}
    threshold: {type: down_by_pp, value: 10}
    preconditions: {min_sample_size: 30, same_dataset_version: true}
    action: create_incident
    enabled: true
""")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE system(id INTEGER PRIMARY KEY, system_code TEXT);
        CREATE TABLE adapter(id INTEGER PRIMARY KEY, adapter_code TEXT, system_id INTEGER);
        CREATE TABLE run(id INTEGER PRIMARY KEY, run_code TEXT UNIQUE, adapter_id INTEGER,
                         adapter_code_snapshot TEXT, started_at TEXT, finished_at TEXT,
                         status TEXT, level TEXT, llm_call_count INTEGER DEFAULT 0);
        CREATE TABLE run_dataset(run_id INTEGER, dataset_code TEXT, dataset_version TEXT);
        CREATE TABLE run_metric(run_id INTEGER, metric_code TEXT, value REAL, computed_at TEXT,
                                caliber_json TEXT, judge_calls INTEGER DEFAULT 0, UNIQUE(run_id, metric_code));
        CREATE TABLE event(id INTEGER PRIMARY KEY, run_id INTEGER, verification_run_id INTEGER);
        CREATE TABLE metric_target(metric_code TEXT, system_id INTEGER, target_value REAL,
                                   target_relation TEXT, tolerance_pp REAL,
                                   effective_from TEXT, effective_to TEXT);
        CREATE TABLE evidence(evidence_code TEXT, related_run_id INTEGER);
        INSERT INTO system VALUES (1, 'SYSTEM'), (2, 'OTHER');
        INSERT INTO adapter VALUES (1, 'ADAPTER', 1), (2, 'ANOTHER', 2);
        INSERT INTO metric_target VALUES ('ndcg', NULL, 0.30, 'gte', 0, '2026-10-01', NULL),
            ('ndcg', 1, 0.70, 'gte', 0, '2026-12-01', '2026-12-14T16:00:00Z'),
            ('ndcg', 1, 0.71, 'gte', 0, '2026-12-14T16:00:00Z', NULL);
        """)
    return path, rules


def insert(path: Path, run_id: int, when: str, *scopes: dict, adapter: int = 1,
           diagnostic: str | None = None, status: str = "completed", level: str = "T2",
           judge_calls: int = 0, retest_of: int | None = None) -> str:
    run_code = f"RUN-{run_id}"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO run(id,run_code,adapter_id,adapter_code_snapshot,started_at,
                   finished_at,status,level) VALUES (?,?,?,?,?,?,?,?)""",
                   (run_id, run_code, adapter, "ADAPTER" if adapter == 1 else "ANOTHER",
                    when, when, status, level))
        if retest_of is not None:
            db.execute("INSERT INTO event(run_id,verification_run_id) VALUES (?,?)", (retest_of, run_id))
        for dataset in sorted({item for entry in scopes for item in entry["datasets"]}):
            db.execute("INSERT INTO run_dataset VALUES (?,?,'v1')", (run_id, dataset))
        db.execute("INSERT INTO run_metric VALUES (?,'ndcg',NULL,'2026-12-15T12:00:00Z',?,?)",
                   (run_id, json.dumps({"scopes": list(scopes), "diagnostic_id": diagnostic,
                                        "task_id": f"TASK-{run_id}"}), judge_calls))
        db.execute("INSERT INTO evidence VALUES (?,?)", (f"E{run_id}", run_id))
    return run_code


def test_two_scopes_are_not_collapsed_and_windows_keep_evidence(shared):
    path, rules = shared
    insert(path, 1, "2026-12-07T12:00:00Z", scope("QA-D1", .9), scope("QA-D2", .8))
    insert(path, 3, "2026-12-08T12:00:00Z", scope("QA-D1", .1), adapter=2)
    anchor = insert(path, 2, "2026-12-14T12:00:00Z", scope("QA-D1", .5, evidence_refs=["E2", "E1"]),
                    scope("QA-D2", .55, scoring_evidence_refs=["E2"]))
    before = path.read_bytes()
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert path.read_bytes() == before
    assert result.log.sources.perception_input == "shared"
    assert result.log.perception.outcome is PerceptionOutcome.INCIDENT
    assert result.log.perception.detail["incident_persisted"] is False
    assert result.context.incident.metric_ids == ["ndcg"]
    assert [(w.dataset_version, [p.value for p in w.points]) for w in result.context.incident.metric_window] == [
        ("QA-D1@v1", [.9, .5]), ("QA-D2@v1", [.8, .55]),
    ]
    assert result.context.incident.evidence_refs == ["E2"]
    assert [r.stage.value for r in result.log.stages] == ["PERCEIVING"]
    assert result.log.total_cost.llm_calls == 0
    points = result.shared_input.points
    assert len(points) == 4
    assert points[-1].effective_target.value == .70  # At start, not at computation time.
    assert points[-1].metric_run_id == "ndcg:QA-D2"
    assert points[-1].sample["valid_count"] == 40  # The configured minimum is 30, not 200.


@pytest.mark.parametrize(("record_kind", "state", "mapped"), [
    ("formal", "observation", "UNCERTAIN"), ("diagnostic", "red", "UNCERTAIN"),
    ("other", "red", "UNCERTAIN"), ("diagnostic", "na", "N_A"), ("diagnostic", "failed", "FAILED"),
])
def test_nonformal_and_unavailable_results_never_trigger(shared, record_kind, state, mapped):
    path, rules = shared
    insert(path, 1, "2026-12-07", scope("QA-D1", .9))
    latest = scope("QA-D1", None, sample={}, record_kind=record_kind, status=state, reason="origin")
    anchor = insert(path, 2, "2026-12-14", latest)
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert result.log.perception.outcome is PerceptionOutcome.RESULT_NOT_READY
    sample = result.shared_input.perception_input.metric_samples[0]
    assert sample.values[-1] is None and sample.sample_sizes[-1] is None
    assert sample.result_statuses[-1] == mapped and sample.status_reasons[-1] == "origin"
    assert result.log.total_cost.llm_calls == 0 and result.context.recipe is None


@pytest.mark.parametrize(("change", "expected"), [
    ("normal", PerceptionOutcome.NO_INCIDENT),
    ("sample", PerceptionOutcome.INSUFFICIENT_SAMPLE),
    ("duplicate-period", PerceptionOutcome.COMPARISON_INVALID),
    ("missing-period", PerceptionOutcome.INSUFFICIENT_SAMPLE),
    ("fingerprint", PerceptionOutcome.COMPARISON_INVALID),
    ("missing-fingerprint", PerceptionOutcome.COMPARISON_INVALID),
    ("dataset-version", PerceptionOutcome.COMPARISON_INVALID),
    ("scoring-version", PerceptionOutcome.COMPARISON_INVALID),
    ("overlap", PerceptionOutcome.COMPARISON_INVALID),
    ("target-changed", PerceptionOutcome.COMPARISON_INVALID),
])
def test_comparability_gate(shared, change, expected):
    path, rules = shared
    insert(path, 1, "2026-11-30" if change == "missing-period" else "2026-12-07", scope("D", .8))
    if change == "duplicate-period":
        insert(path, 3, "2026-12-08", scope("D", .8))
    latest = scope("D", .79 if change == "normal" else .45)
    if change == "sample":
        latest["sample"]["valid_count"] = 29
    if change == "fingerprint":
        latest["provenance"]["fingerprints"]["D"]["dataset"] = "D2"
    if change == "missing-fingerprint":
        del latest["provenance"]["fingerprints"]["D"]["corpus"]
    if change == "dataset-version":
        latest["provenance"]["dataset_versions"]["D"] = "v2"
    if change == "scoring-version":
        latest["provenance"]["scoring_version"] = "s2"
    if change == "overlap":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO metric_target VALUES ('ndcg', 1, .75, 'gte', 0, '2026-12-13', NULL)")
    anchor = insert(path, 2, "2026-12-14T16:00:00Z" if change == "target-changed" else "2026-12-14", latest)
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert result.log.perception.outcome is expected
    assert result.log.total_cost.llm_calls == 0 and result.context.recipe is None


def test_cli_exports_scope_data_and_global_fallback(shared, tmp_path):
    from openkb_eval.agent_cli.main import app

    path, rules = shared
    anchor = insert(path, 1, "2026-11-30", scope("D", .85, status="observation"))
    output = tmp_path / "shared.json"
    result = CliRunner().invoke(app, ["demo", "--shared", str(path), "--shared-run", anchor,
                                      "--rules", str(rules), "--result-json", str(output), "--mock"])
    assert result.exit_code == 2, result.output  # Observation, not a recognized failure of the CLI.
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["shared"]["points"][0]["effective_target"]["source"] == "global"
    assert payload["shared"]["assessment"]["outcome"] == "RESULT_NOT_READY"
    assert payload["calls"]["llm_calls"] == 0
    assert CliRunner().invoke(app, ["demo", "--shared-run", anchor, "--mock"]).exit_code == 2


def test_shared_missing_database_not_created(shared, tmp_path):
    _, rules = shared
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(ConfigError, match="无法按 v1.3"):
        load_shared_batch(missing, "RUN-1", FileRuleRepository(rules).load_active())
    assert not missing.exists()


def test_scope_id_and_run_dataset_snapshot_are_authoritative(shared):
    path, rules = shared

    def scopes(value):
        rows = [scope("QA-D1", value, metric_run_id=f"ndcg:QA-D1:{name}") for name in ("A", "B")]
        for row in rows:
            del row["provenance"]["dataset_versions"]
        return rows

    insert(path, 1, "2026-12-07", *scopes(.8))
    anchor = insert(path, 2, "2026-12-14", *scopes(.5))
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert [window.scope_key for window in result.context.incident.metric_window] == [
        "ndcg:QA-D1:A", "ndcg:QA-D1:B",
    ]
    assert result.shared_input.points[-1].task_id == "TASK-2"


def test_retest_and_action_do_not_displace_formal_history(shared):
    path, rules = shared
    insert(path, 1, "2026-12-07", scope("D", .8))
    insert(path, 3, "2026-12-08", scope("D", .5), diagnostic="ACTION-3")
    insert(path, 4, "2026-12-09", scope("D", .5), retest_of=1)
    anchor = insert(path, 2, "2026-12-14", scope("D", .5))
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert result.log.perception.outcome is PerceptionOutcome.INCIDENT
    assert result.shared_input.perception_input.metric_samples[0].batch_ids == ("RUN-1", "RUN-2")
    excluded = [p for p in result.shared_input.points if p.diagnostic_origin]
    assert [(p.run_code, p.diagnostic_id) for p in excluded] == [("RUN-3", "ACTION-3"), ("RUN-4", None)]


@pytest.mark.parametrize(("state", "coverage", "level", "judge_calls", "outcome"), [
    ("running", True, "T2", 0, PerceptionOutcome.RESULT_NOT_READY),
    ("partial", False, "T2", 0, PerceptionOutcome.RESULT_NOT_READY),
    ("partial", True, "T2", 0, PerceptionOutcome.INCIDENT),
    ("completed", True, "T0", 1, PerceptionOutcome.RESULT_NOT_READY),
    ("completed", True, "T0", 0, PerceptionOutcome.INCIDENT),
])
def test_ended_batch_coverage_and_t0_read_guard(shared, state, coverage, level, judge_calls, outcome):
    path, rules = shared
    insert(path, 1, "2026-12-07", scope("D", .8))
    anchor = insert(path, 2, "2026-12-14", scope("D", .5, coverage={"complete": coverage}),
                    status=state, level=level, judge_calls=judge_calls)
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert result.log.perception.outcome is outcome
    assert result.log.total_cost.llm_calls == 0
