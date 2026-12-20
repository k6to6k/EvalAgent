"""Local v1.3 contract fixtures, not evidence of real degradation."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from openkb_eval.core.errors import ConfigError
from openkb_eval.core.models import PerceptionOutcome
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
    from openkb_eval.cli.main import app

    path, rules = shared
    anchor = insert(path, 1, "2026-11-30", scope("D", .85, status="observation"))
    output = tmp_path / "shared.json"
    result = CliRunner().invoke(app, ["demo", "--shared", str(path), "--shared-run", anchor,
                                      "--rules", str(rules), "--result-json", str(output), "--mock"])
    assert result.exit_code == 2, result.output  # Observation, not a recognized failure of the CLI.
    payload = json.loads(output.read_text())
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


def test_shared_fingerprints_follow_rule_window(shared):
    from openkb_eval.evolve.rules import load_ruleset
    from openkb_eval.evolve.stages.perception import _tail

    path, rules = shared
    insert(path, 1, "2026-12-07", scope("D", .8))
    item = scope("D", .6)
    item["provenance"]["fingerprints"]["D"]["corpus"] = "new"
    anchor = insert(path, 2, "2026-12-14", item)
    batch = load_shared_batch(path, anchor, load_ruleset(rules))
    sample = batch.perception_input.metric_samples[0]
    assert sample.point_fingerprints[0] == {"corpus": "C", "dataset": "D"}
    assert _tail(sample, 1).point_fingerprints == ({"corpus": "new", "dataset": "D"},)


def test_uncovered_metric_does_not_hide_covered_scope_blocker(shared):
    path, rules = shared
    anchor = insert(path, 1, "2026-12-07", scope("D", .8, status="observation"))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO run_metric SELECT run_id,'aux',value,computed_at,caliber_json,"
                   "judge_calls FROM run_metric WHERE metric_code='ndcg'")
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assessment = result.log.perception
    assert assessment.outcome is PerceptionOutcome.RESULT_NOT_READY
    assert result.context.incident is None
    assert assessment.detail["metric_id"] == "ndcg"
    assert any(i.get("error_kind") == "NO_APPLICABLE_RULE"
               for i in assessment.detail["metric_issues"])
    coverage = {item["metric_id"]: item for item in assessment.detail["rule_coverage"]}
    assert coverage["aux"]["active_rules"] == []
    assert coverage["ndcg"]["active_rules"][0]["periods_required"] == 2
    assert not coverage["ndcg"]["evaluated"]


def test_unverified_fingerprint_never_qualifies(shared):
    path, rules = shared
    insert(path, 1, "2026-12-07", scope("D", .9))
    item = scope("D", .45)
    item["provenance"]["fingerprints"]["D"]["dataset"] = "UNVERIFIED"
    anchor = insert(path, 2, "2026-12-14", item)
    result = run_demo(rules_path=rules, shared=(path, anchor), mock=True)
    assert result.log.perception.outcome is PerceptionOutcome.COMPARISON_INVALID
    assert "缺语料或题集指纹" in result.log.perception.detail["error_reason"]


def test_pending_preview_is_read_only_even_when_matched(shared):
    from openkb_eval.evolve.shared_review import review

    path, rules = shared
    rules.write_text("review_pending: true\n" + rules.read_text())
    insert(path, 1, "2026-12-07", scope("D", .9))
    anchor = insert(path, 2, "2026-12-14", scope("D", .45))
    before = path.read_bytes()
    result = review(path, anchor, rules)
    assert result["review_pending"] and result["assessment"]["outcome"] == "INCIDENT"
    assert not result["incident_persisted"] and not result["planning_started"]
    assert result["llm_calls"] == 0 and path.read_bytes() == before


def test_qualified_fixture_reopens_incident_and_passes_planning_gate(shared, tmp_path):
    """Contract test only. The fixture is not a production degradation report."""
    from openkb_eval.core.models import TriggerLevel
    from openkb_eval.core.registry import ToolRegistry
    from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
    from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
    from openkb_eval.evolve.llm.mock_client import MockLLMClient
    from openkb_eval.evolve.rules import load_ruleset
    from openkb_eval.evolve.stages.perception import PerceptionStage
    from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage

    path, rules_path = shared
    rules = load_ruleset(rules_path)
    insert(path, 1, "2026-12-07", scope("D", .9, evidence_refs=["E1"]))
    anchor = insert(path, 2, "2026-12-14", scope("D", .45, evidence_refs=["E2"]))
    data = load_shared_batch(path, anchor, rules).perception_input
    destination = tmp_path / "incidents.sqlite3"
    planner = PlanningStage(MockLLMClient({}), ToolRegistry(), PlanningInput((), {}))
    ids = []
    for disposition in ("created", "replayed"):
        ctx = RunContext(
            run_id="TEST-SHARED-1", target_id=data.target_id, trigger_level=TriggerLevel.T2,
            trigger_source="contract-test", trigger_time=utcnow(), budget=BudgetLedger(),
            is_mock=False,
        )
        with SqliteIncidentStore(destination) as store:
            PerceptionStage(rules, data, incident_store=store).run(ctx)
            assert ctx.perception.outcome is PerceptionOutcome.INCIDENT
            assert ctx.perception.detail["incident_resolution"] == disposition
            assert ctx.perception.detail["incident_persisted"]
            assert planner._check_entry(ctx) is None
            assert ctx.budget.llm_calls == 0
            ids.append(ctx.incident.incident_id)
    assert ids[0] == ids[1]
    with SqliteIncidentStore(destination) as store:
        assert store.get(ids[0]).evidence_refs == ["E1", "E2"]
        assert store.run_ids(ids[0]) == ("TEST-SHARED-1",)


def test_scope_without_any_active_rule_still_fails(shared):
    path, rules = shared
    rules.write_text(rules.read_text().replace("metric_ids: [ndcg]", "metric_ids: [other]"))
    anchor = insert(path, 1, "2026-12-07", scope("D", .9))
    assessment = run_demo(rules_path=rules, shared=(path, anchor), mock=True).log.perception
    assert assessment.outcome is PerceptionOutcome.RULE_CONFIG_ERROR
    assert assessment.detail["error_kind"] == "NO_APPLICABLE_RULE"
    assert assessment.detail["rule_coverage"][0]["active_rules"] == []


# ---------------------------------------------------------------------------
# P0-2: real perception, target-line rules, strict qualification and generic entry
# ---------------------------------------------------------------------------


def _target_rule(threshold_type, *, require_formal=True, require_ci=True, require_reportable=True):
    from openkb_eval.evolve.rules import (
        AppliesTo, DegradationRule, Preconditions, RuleAction, ThresholdType,
    )

    return DegradationRule(
        rule_id="TARGET-LINE", rule_version="1", applies_to=AppliesTo(("ndcg",)),
        window_periods=1, threshold_type=ThresholdType(threshold_type), threshold_value=0.0,
        preconditions=Preconditions(
            min_sample_size=30, same_dataset_version=True,
            require_formal=require_formal, require_reportable=require_reportable,
            require_ci_confirmation=require_ci,
        ),
        action=RuleAction.CREATE_INCIDENT, enabled=True,
    )


def _evaluate_target(rule, value, *, upper, lower=0.1, target_value=0.71,
                     target_relation="gte", record_kind="formal", source_status="red",
                     reportable=True):
    from openkb_eval.evolve.rules import MetricSample, evaluate_rule

    sample = MetricSample(
        metric_id="ndcg", dataset_version="D@v1", periods=("2026-W50",), values=(value,),
        sample_sizes=(40,), point_ci_lowers=(lower,), point_ci_uppers=(upper,),
        point_targets=({"value": target_value, "relation": target_relation},),
        point_record_kinds=(record_kind,), point_source_statuses=(source_status,),
        point_reportable=(reportable,),
    )
    return evaluate_rule(rule, sample)


def test_below_target_uses_effective_target_and_ci_confirmation():
    from openkb_eval.evolve.rules import ThresholdType

    rule = _target_rule(ThresholdType.BELOW_TARGET.value)
    hit = _evaluate_target(rule, .45, upper=.50)
    assert hit.status == "MATCHED" and hit.matched
    assert "0.71" in hit.reason and "0.5" in hit.reason
    # Point estimate is below target, but the CI still crosses it -> do not open Incident.
    straddle = _evaluate_target(rule, .45, upper=.80)
    assert straddle.status == "NOT_MATCHED" and not straddle.matched
    assert "置信区间" in straddle.reason
    # A different target line is read from the input, never from a hard-coded 0.90.
    higher = _evaluate_target(rule, .75, upper=.78, target_value=.80)
    assert higher.status == "MATCHED"
    # Missing target line is a comparability failure, not a silent miss.
    from openkb_eval.evolve.rules import MetricSample, evaluate_rule
    missing = MetricSample(
        metric_id="ndcg", dataset_version="D@v1", periods=("2026-W50",), values=(.45,),
        sample_sizes=(40,), point_ci_lowers=(.1,), point_ci_uppers=(.5,),
        point_record_kinds=("formal",), point_source_statuses=("red",),
        point_reportable=(True,),
    )
    no_target = evaluate_rule(rule, missing)
    assert no_target.status == "COMPARISON_INVALID" and not no_target.matched
    assert "目标线" in no_target.reason


def test_above_target_and_formal_record_qualification():
    from openkb_eval.evolve.rules import ThresholdType

    rule = _target_rule(ThresholdType.ABOVE_TARGET.value)
    hit = _evaluate_target(
        rule, .90, upper=.99, lower=.85, target_value=.80, target_relation="lte",
    )
    assert hit.status == "MATCHED" and hit.matched
    straddle = _evaluate_target(
        rule, .90, upper=.99, lower=.70, target_value=.80, target_relation="lte",
    )
    assert straddle.status == "NOT_MATCHED"
    nonformal = _evaluate_target(rule, .90, upper=.99, lower=.85, target_value=.80,
                                 target_relation="lte", record_kind="observation")
    assert nonformal.status == "RESULT_NOT_READY" and not nonformal.matched
    assert "formal" in nonformal.reason
    not_reportable = _evaluate_target(rule, .90, upper=.99, lower=.85, target_value=.80,
                                      target_relation="lte", reportable=False)
    assert not_reportable.status == "RESULT_NOT_READY"
    assert "reportable" in not_reportable.reason


def _target_rules_file(tmp_path: Path, *, pending: bool = False) -> Path:
    path = tmp_path / "target_rules.yaml"
    path.write_text(
        ("review_pending: true\n" if pending else "") + """
rules_version: target-line-test
is_example: false
rules:
  - rule_id: TARGET-LINE
    rule_version: '1'
    applies_to: {metric_ids: [ndcg]}
    window: {periods: 1}
    threshold: {type: below_target}
    preconditions: {min_sample_size: 30, same_dataset_version: true,
                    require_formal: true, require_reportable: true,
                    require_ci_confirmation: true}
    action: create_incident
    enabled: true
""", encoding="utf-8",
    )
    return path


def test_shared_perceive_persists_incident_replays_and_reopens(shared, tmp_path):
    from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
    from openkb_eval.evolve.shared_review import perceive

    path, _rules = shared
    anchor = insert(
        path, 1, "2026-12-15T17:00:00+08:00",
        scope("D", .45, confidence_interval={"lower": .10, "upper": .50},
              evidence_refs=["E1"], qualification={"reportable": True, "reason": None},
              presentation={"eligible_by_sample_size": True}, coverage={"complete": True}),
    )
    rules = _target_rules_file(tmp_path)
    db = tmp_path / "incidents.sqlite3"
    first = perceive(path, anchor, rules, incident_db=db, run_id="P02-SHARED-1")
    assert first["assessment"]["outcome"] == "INCIDENT"
    assert first["preview"] is False and first["incident_persisted"] is True
    assert first["llm_calls"] == 0 and first["planning_started"] is False
    assert first["assessment"]["detail"]["incident_resolution"] == "created"
    assert first["incident"] is not None and first["incident"]["evidence_refs"] == ["E1"]
    incident_id = first["incident"]["incident_id"]
    second = perceive(path, anchor, rules, incident_db=db, run_id="P02-SHARED-1")
    assert second["incident"]["incident_id"] == incident_id
    assert second["assessment"]["detail"]["incident_resolution"] == "replayed"
    with SqliteIncidentStore(db) as store:
        stored = store.get(incident_id)
        assert stored is not None and stored.evidence_refs == ["E1"]
        assert store.run_ids(incident_id) == ("P02-SHARED-1",)
    # Diagnostic / observation input never creates an Incident through the same entry.
    odd_anchor = insert(path, 2, "2026-12-15T18:00:00+08:00",
                        scope("D", .10, status="observation"))
    negative = perceive(path, odd_anchor, rules, incident_db=tmp_path / "negative.sqlite3",
                        run_id="P02-SHARED-OBS")
    assert negative["incident"] is None and negative["incident_persisted"] is False
    assert negative["assessment"]["outcome"] != "INCIDENT"
    assert negative["llm_calls"] == 0


def test_shared_perceive_rejects_pending_rule(tmp_path, shared):
    from openkb_eval.core.errors import ConfigError
    from openkb_eval.evolve.shared_review import perceive

    path, _rules = shared
    anchor = insert(path, 1, "2026-12-15T17:00:00+08:00", scope("D", .45))
    with pytest.raises(ConfigError) as error:
        perceive(path, anchor, _target_rules_file(tmp_path, pending=True),
                 incident_db=tmp_path / "incidents.sqlite3", run_id="P02-PENDING")
    assert error.value.error_code == "RULE_REVIEW_PENDING"


def test_shared_reportable_and_coverage_qualification_gate(shared, tmp_path):
    from openkb_eval.evolve.shared_review import perceive

    path, _rules = shared
    anchor = insert(
        path, 1, "2026-12-15T17:00:00+08:00",
        scope("D", .45, confidence_interval={"lower": .10, "upper": .50},
              qualification={"reportable": False, "reason": "有效题数不足 100"},
              presentation={"eligible_by_sample_size": True}, coverage={"complete": True}),
    )
    result = perceive(path, anchor, _target_rules_file(tmp_path),
                      incident_db=tmp_path / "incidents.sqlite3", run_id="P02-UNREPORTABLE")
    assert result["incident"] is None and not result["incident_persisted"]
    assert result["assessment"]["outcome"] == "RESULT_NOT_READY"
    assert "不可报告" in result["assessment"]["reason"]
    coverage = result["assessment"]["detail"]["rule_coverage"][0]
    assert coverage["latest_reportable"] is False
    assert coverage["latest_coverage_complete"] is True
    assert result["assessment"]["detail"]["unassessed_scopes"] == [
        {"metric_id": "ndcg", "scope_key": "ndcg:D"}
    ]
