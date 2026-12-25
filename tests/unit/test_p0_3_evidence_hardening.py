"""P0-3 hardening: corrupted, cross-run and duplicate evidence must not queue/approve."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import AgentRunTerminalState
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision, ProposalLifecycleService
from openkb_eval.evolve.proposal_store import ProposalPersistenceError, ProposalSubmission
from openkb_eval.evolve.tools.handoff_metric import AsyncMockMetricRunTool, MockMetricTaskService


def _metric(scenario):
    return AsyncMockMetricRunTool(
        MockMetricTaskService(scenario["metrics"], pending_polls=1), sleep=lambda _: None,
    )


def _scenario():
    scenario = load_scenario(DEFAULT_SCENARIO)
    scenario["attribution"]["change_proposals"][0]["evidence_chain"] = ["EV-01", "EV-02", "EV-03"]
    return scenario


def _prepare(tmp_path: Path, run_id: str = "RUN-HARDEN-1"):
    db_path = tmp_path / "eval.sqlite"
    payload_dir = tmp_path / "payloads"
    db = sqlite3.connect(db_path)
    runtime = HandoffEvolutionRuntime(db, payload_dir)
    scenario = _scenario()
    result = runtime.run(scenario, run_id=run_id, metric_tool=_metric(scenario))
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    draft = db.execute(
        "SELECT loop_id, attribution_id, payload, evidence_codes_json FROM handoff_proposal_draft"
    ).fetchone()
    submission = ProposalSubmission.model_validate_json(draft[2])
    codes = json.loads(draft[3])
    action_codes = {
        row[0]: row[1] for row in db.execute(
            "SELECT local_evidence_id, evidence_code FROM handoff_evidence ORDER BY evidence_code"
        )
    }
    change = db.execute("SELECT chg_code FROM change_request").fetchone()
    return db, runtime, submission, codes, action_codes, change[0], draft[0], draft[1]


def _payload_ref(db: sqlite3.Connection, code: str) -> Path:
    return Path(db.execute(
        "SELECT payload_ref FROM handoff_evidence WHERE evidence_code=?", (code,),
    ).fetchone()[0])


def test_corrupted_existing_evidence_blocks_new_draft(tmp_path):
    db, runtime, submission, codes, action_codes, _change, loop_id, attr_id = _prepare(tmp_path)
    _payload_ref(db, action_codes["EV-02"]).write_bytes(b"{}")
    altered = submission.model_copy(update={
        "proposal": submission.proposal.model_copy(update={"proposal_id": "PROP-CORRUPT-SAVE"}),
    })
    before = db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0]
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.save_drafts(loop_id, attr_id, [altered], evidence_codes={
            "EV-01": action_codes["EV-01"], "EV-02": action_codes["EV-02"],
            "EV-03": action_codes["EV-03"],
        })
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == before
    db.close()


def test_post_save_evidence_corruption_blocks_approval_and_enqueue(tmp_path):
    db, runtime, submission, _codes, action_codes, change_code, _loop, _attr = _prepare(tmp_path)
    _payload_ref(db, action_codes["EV-03"]).write_bytes(b"{}")
    lifecycle = ProposalLifecycleService(
        runtime.proposal_store,
        approval_role=lambda actor, _sub: "quality" if actor == "reviewer_a" else None,
    )
    with pytest.raises(ProposalPersistenceError):
        lifecycle.record_approval(
            change_code, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE, reason="corrupt test",
        )
    assert db.execute("SELECT count(*) FROM proposal_lifecycle_event").fetchone()[0] == 0
    # Simulate a draft persisted before enqueue: remove the queued projection and retry enqueue.
    db.execute("DELETE FROM handoff_proposal_queue WHERE proposal_ref=?", (change_code,))
    db.execute("DELETE FROM handoff_proposal_risk WHERE proposal_ref=?", (change_code,))
    db.execute("DELETE FROM change_request WHERE chg_code=?", (change_code,))
    db.commit()
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.enqueue([submission])
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM change_request").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM handoff_proposal_queue").fetchone()[0] == 0
    db.close()


def test_cross_run_mapping_is_rejected(tmp_path):
    db, runtime, first_sub, _codes, _first_actions, _first_change, first_loop, first_attr = _prepare(tmp_path)
    second = _scenario()
    second["attribution"]["change_proposals"][0]["proposal_id"] = "PROP-SECOND"
    result = runtime.run(second, run_id="RUN-HARDEN-2", metric_tool=_metric(second))
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    second_loop = db.execute(
        "SELECT loop_id FROM handoff_proposal_draft WHERE run_id='RUN-HARDEN-2'"
    ).fetchone()[0]
    assert second_loop != first_loop
    second_codes = {
        row[0]: row[1] for row in db.execute(
            "SELECT e.local_evidence_id, e.evidence_code FROM handoff_evidence e "
            "JOIN handoff_step_result s ON s.id=e.step_result_id "
            "JOIN eval_recipe r ON r.id=s.recipe_id WHERE r.loop_id=?", (second_loop,),
        )
    }
    altered = first_sub.model_copy(update={
        "proposal": first_sub.proposal.model_copy(update={"proposal_id": "PROP-CROSS-RUN"}),
    })
    before = db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0]
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.save_drafts(first_loop, first_attr, [altered], evidence_codes={
            "EV-01": second_codes["EV-01"], "EV-02": second_codes["EV-02"],
            "EV-03": second_codes["EV-03"],
        })
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == before
    db.close()


def test_duplicate_or_swapped_alias_mapping_is_rejected(tmp_path):
    db, runtime, submission, _codes, action_codes, _change, loop_id, attr_id = _prepare(tmp_path)
    before = db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0]
    duplicate = submission.model_copy(update={
        "proposal": submission.proposal.model_copy(update={"proposal_id": "PROP-DUP-MAP"}),
    })
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.save_drafts(loop_id, attr_id, [duplicate], evidence_codes={
            "EV-01": action_codes["EV-01"], "EV-02": action_codes["EV-02"],
            "EV-03": action_codes["EV-02"],
        })
    swapped = submission.model_copy(update={
        "proposal": submission.proposal.model_copy(update={"proposal_id": "PROP-SWAP-MAP"}),
    })
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.save_drafts(loop_id, attr_id, [swapped], evidence_codes={
            "EV-01": action_codes["EV-01"], "EV-02": action_codes["EV-03"],
            "EV-03": action_codes["EV-02"],
        })
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == before
    db.close()


def test_consistent_foreign_run_id_is_rejected(tmp_path):
    db, runtime, submission, _codes, action_codes, _change, loop_id, attr_id = _prepare(tmp_path)
    altered = submission.model_copy(update={
        "run_id": "RUN-FOREIGN",
        "proposal": submission.proposal.model_copy(update={"proposal_id": "PROP-FOREIGN-RUN"}),
    })
    before = db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0]
    with pytest.raises(ProposalPersistenceError, match="run_id"):
        runtime.proposal_store.save_drafts(loop_id, attr_id, [altered], evidence_codes={
            "EV-01": action_codes["EV-01"], "EV-02": action_codes["EV-02"],
            "EV-03": action_codes["EV-03"],
        })
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == before
    db.close()


def test_outside_root_evidence_copy_with_same_digest_is_rejected(tmp_path):
    db, runtime, submission, _codes, action_codes, _change, loop_id, attr_id = _prepare(tmp_path)
    original = _payload_ref(db, action_codes["EV-03"])
    outside = tmp_path / "outside-copy.json"
    outside.write_bytes(original.read_bytes())  # identical bytes + identical sha256
    db.execute("UPDATE handoff_evidence SET payload_ref=? WHERE evidence_code=?",
               (str(outside), action_codes["EV-03"]))
    db.commit()
    altered = submission.model_copy(update={
        "proposal": submission.proposal.model_copy(update={"proposal_id": "PROP-OUTSIDE-COPY"}),
    })
    before = db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0]
    with pytest.raises(ProposalPersistenceError):
        runtime.proposal_store.save_drafts(loop_id, attr_id, [altered], evidence_codes={
            "EV-01": action_codes["EV-01"], "EV-02": action_codes["EV-02"],
            "EV-03": action_codes["EV-03"],
        })
    assert db.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == before
    db.close()
