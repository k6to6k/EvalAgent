"""W2 regressions: storage preflight and require-evidence rule gate."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.evolve.management.service import ManagementService
from openkb_eval.evolve.rules import FileRuleRepository, MetricSample, evaluate_rule


def test_proposal_db_same_as_handoff_db_fails_before_side_effects(tmp_path: Path) -> None:
    handoff = tmp_path / "handoff.sqlite"
    with closing(sqlite3.connect(handoff)) as db, db:
        db.execute("CREATE TABLE handoff_proposal_queue (id INTEGER PRIMARY KEY)")
        db.execute("CREATE TABLE handoff_proposal_draft (id INTEGER PRIMARY KEY)")
    with pytest.raises(ValueError, match="同一正式交接库"):
        ManagementService(handoff, proposal_db=handoff)
    # reject before DDL/side effects: the handoff file still has only its two original tables
    with closing(sqlite3.connect(handoff)) as db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            "handoff_proposal_queue", "handoff_proposal_draft",
        }


def test_incompatible_independent_proposal_db_is_diagnosed(tmp_path: Path) -> None:
    bad = tmp_path / "not-a-proposal-store.sqlite"
    with closing(sqlite3.connect(bad)) as db, db:
        db.execute("CREATE TABLE change_proposal (proposal_ref TEXT PRIMARY KEY)")
    main = tmp_path / "management.sqlite"
    with pytest.raises(ValueError, match="proposal_ref/payload"):
        ManagementService(main, proposal_db=bad)
    assert not main.exists()


def _rule():
    path = Path(__file__).resolve().parents[3] / "src/openkb_eval/evolve/candidate_acceptance.yaml"
    return FileRuleRepository(path).load_active().rules[0]


def _sample(**overrides):
    data = dict(
        metric_id="recall_in_domain", target_id="s4_candidates",
        dataset_version="QA-D1@cb1e9b17e35e8f17", periods=("2026-12-14",),
        values=(0.80,), sample_sizes=(252,), result_statuses=("MEASURABLE",),
        point_record_kinds=("formal",), point_reportable=(True,),
        point_targets=({"relation": "gte", "value": 0.9},),
        point_ci_uppers=(0.85,), point_evidence_refs=(("EV-01",),),
    )
    data.update(overrides)
    return MetricSample(**data)


def test_require_evidence_blocks_empty_or_missing_current_run_refs() -> None:
    rule = _rule()
    assert rule.preconditions.require_evidence is True
    for refs in ((), ((),)):
        result = evaluate_rule(rule, _sample(point_evidence_refs=refs))
        assert not result.matched and result.status == "COMPARISON_INVALID"
        assert "证据引用" in result.reason
    ok = evaluate_rule(rule, _sample())
    assert ok.matched and ok.status == "MATCHED"
