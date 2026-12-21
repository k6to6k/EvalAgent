"""W4: original real S4 candidate proposal enters formal handoff unchanged.

Migrated from B for legacy regression only; imports adapted to A's
``agent_core``.  The candidate path remains explicit-only, never default.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    ProposalStatus,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve.candidate_handoff import (
    CandidateHandoffError,
    import_candidate_proposal,
)
from openkb_eval.evolve.change_executor_router import build_change_executor_router
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.proposal_capability import assess_proposal_capability
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision, ProposalLifecycleService
from openkb_eval.evolve.proposal_store import ProposalSubmission, SqliteProposalStore, _prepare

RUN_ID = "S4-88c8c30811634344944808f049644989"
BATCH = "88c8c30811634344944808f049644989"
PROPOSAL_ID = f"PROP-{RUN_ID}"
OCCURRED = "2026-12-20T19:03:28.177329+00:00"
STATS = {
    "metric.recount": {"total": 252, "hits_at_5": 214, "target": 0.9, "ci_upper": 0.8928571428571429},
    "metric.compare_depth": {"total": 252, "hits_at_5_from_10": 223, "recovered": 9, "lost": 0},
}


def _submission(*, is_mock: bool = False) -> ProposalSubmission:
    return ProposalSubmission(
        run_id=RUN_ID, round=1, target_id="s4_candidates", recipe_id=f"RCP-{RUN_ID}",
        is_mock=is_mock,
        proposal=ChangeProposal(
            proposal_id=PROPOSAL_ID,
            incident_ref=f"INC-{RUN_ID}",
            attribution_ref=f"ATTR-{RUN_ID}",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component="candidate_bm25_retrieval",
            change_content=ChangeContent(before={"candidate_depth": 5}, after={"candidate_depth": 10}),
            rationale="相同样本下深度10净改善9条且无丢失；仅隔离验证，须人工审批。",
            evidence_chain=["EV-01", "EV-02"],
            expected_gain="预计命中率由84.92%提升至约88.49%，仍低于90%。",
            rollback_plan="立即切回候选深度5配置。",
            verification_recipe="同252题、同排序配置配对复测。",
            risk_level=RiskLevel.HIGH,
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
                locator=f"report://{BATCH}/metric.recount",
                produced_by_step=1, is_mock=is_mock,
            ),
            EvidenceRef(
                evidence_id="EV-02", source=EvidenceSource.METRIC_RESULT,
                locator=f"report://{BATCH}/metric.compare_depth",
                produced_by_step=2, is_mock=is_mock,
            ),
        ),
    )


def _source(tmp_path: Path, *, is_mock: bool = False) -> tuple[Path, str, str]:
    source = tmp_path / "source"
    source.mkdir(parents=True)
    submission = _submission(is_mock=is_mock)
    ref = submission.proposal.proposal_id  # replaced immediately with canonical reference
    with SqliteProposalStore(source / "proposals.sqlite3") as store:
        queued = store.enqueue([submission])[0].record
        assert queued is not None
        ref = queued.proposal_ref
    # The legacy fixture's initial event time is part of what must be preserved.
    with closing(sqlite3.connect(source / "proposals.sqlite3")) as conn, conn:
        conn.execute(
            "UPDATE proposal_lifecycle_event SET occurred_at=? WHERE proposal_ref=?",
            (OCCURRED, ref),
        )
        payload = conn.execute(
            "SELECT payload FROM change_proposal WHERE proposal_ref=?", (ref,),
        ).fetchone()[0]
    stages = [
        {"stage": "PERCEIVING", "status": "INCIDENT", "started_at": "2026-12-20T19:03:03Z",
         "ended_at": "2026-12-20T19:03:03.188949Z"},
        {"stage": "PLANNING", "status": "PLAN_OK", "ended_at": "2026-12-20T19:03:13.778888Z"},
        {"stage": "ACTING", "status": "ACTION_OK", "ended_at": "2026-12-20T19:03:13.779Z"},
        {"stage": "ATTRIBUTING", "status": "ATTRIBUTED", "ended_at": "2026-12-20T19:03:20Z"},
        {"stage": "EVOLVING", "status": "QUEUED", "ended_at": "2026-12-20T19:03:28.177Z"},
    ]
    incident = {
        "incident_id": f"INC-{RUN_ID}", "target_id": "s4_candidates",
        "trigger_type": "metric_drop", "triggered_at": "2026-12-20T19:03:03.177225Z",
        "metric_ids": ["recall_in_domain"],
        "metric_window": [{
            "metric_id": "recall_in_domain", "dataset_version": "QA-D1@cb1e9b17e35e8f17",
            "points": [{"period": "2026-12-14", "value": 0.8492063492063492, "sample_size": 252}],
        }],
        "dataset_versions": ["QA-D1@cb1e9b17e35e8f17"],
        "rule_refs": ["S4-D1-LOCAL-TARGET@1"],
        "summary": "S4-D1-LOCAL-TARGET: 最新值 0.8492 低于生效目标线 0.9",
        "evidence_refs": [],
    }
    run = {
        "run_id": RUN_ID, "terminal_state": "COMPLETED",
        "completed_scope": "PERCEIVING/PLANNING/ACTING/ATTRIBUTING/EVOLVING",
        "trigger": {"level": "T2", "source": "candidate-acceptance", "timestamp": incident["triggered_at"]},
        "stages": stages, "total_cost": {"llm_calls": 2, "tokens_in": 100, "tokens_out": 50},
        "mock_boundary": {"probe": False, "metric": False, "llm": False, "dataset": False},
        "sources": {"llm": "online", "perception_input": "shared", "probe": "not_used",
                    "metric": "replay", "dataset": "replay", "persistence": "local_sqlite"},
        "rules_version": "S4-rules@1",
        "perception": {
            "outcome": "INCIDENT", "incident": incident,
            "detail": {"rule_coverage": [{"latest_target": {"value": 0.9}}]},
        },
    }
    (source / "run.json").write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
    (source / "statistics.json").write_text(json.dumps(STATS, ensure_ascii=False), encoding="utf-8")
    (source / "proposal.json").write_text(
        submission.proposal.model_dump_json(indent=2), encoding="utf-8",
    )
    (source / "runs.sqlite3").write_bytes(b"legacy-run-log-fixture")
    (source / "incidents.sqlite3").write_bytes(b"legacy-incident-fixture")
    return source, ref, payload


def _hashes(folder: Path) -> dict[str, str]:
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}


def test_original_proposal_is_preserved_and_formally_readable_idempotently(tmp_path: Path) -> None:
    source, ref, payload = _source(tmp_path)
    expected_ref, expected_payload = _prepare(_submission())
    assert (ref, payload) == (expected_ref, expected_payload)
    before = _hashes(source)
    out = tmp_path / "formal" / "handoff.sqlite"

    first = import_candidate_proposal(source, output_database=out)
    assert first.created is True and first.proposal_ref == ref
    assert first.database == out.resolve()
    assert first.evidence_dir == out.with_name(out.name + ".evidence").resolve()
    assert first.manifest_path.is_file()
    assert _hashes(source) == before
    assert first.manifest["canonical_payload_preserved"] is True
    assert first.manifest["source_event"]["event_ref"] == ref.replace("proposal:", "proposal-event:", 1)
    assert len(first.manifest["formal"]["evidence"]) == 2

    with closing(sqlite3.connect(out)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM handoff_proposal_queue").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM change_request").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM handoff_evidence").fetchone()[0] == 2
        draft_payload = conn.execute("SELECT payload FROM handoff_proposal_draft").fetchone()[0]
        assert draft_payload == payload
        queue = conn.execute("SELECT * FROM handoff_proposal_queue").fetchone()
        assert queue["event_ref"] == ref.replace("proposal:", "proposal-event:", 1)
        assert queue["occurred_at"] == OCCURRED
        change = conn.execute("SELECT * FROM change_request").fetchone()
        assert change["status"] == "pending" and change["required_approvals"] == 2
        assert change["created_at"] == OCCURRED
        assert json.loads(change["change_content"]) == {"before": {"candidate_depth": 5}, "after": {"candidate_depth": 10}}
        assert conn.execute("SELECT run_id FROM handoff_run_link").fetchone()[0] == RUN_ID
        for evidence in first.manifest["formal"]["evidence"]:
            raw = Path(evidence["payload_ref"]).read_bytes()
            archive = json.loads(raw)
            assert sha256(raw).hexdigest() == evidence["payload_digest"]
            assert archive["payload"]["original_statistics"] == STATS[evidence["tool"]]

    store = FormalProposalStore(
        sqlite3.connect(out), payload_root=first.evidence_dir,
    )
    record = store.get(ref)
    assert record is not None and record.status is ProposalStatus.PENDING
    assert record.event.event_ref == ref.replace("proposal:", "proposal-event:", 1)
    assert record.event.occurred_at.isoformat() == OCCURRED
    assert record.later_events == ()
    assert record.submission.proposal.change_content.model_dump() == {
        "before": {"candidate_depth": 5}, "after": {"candidate_depth": 10},
    }
    assert record.risk_snapshot["effective"] == "HIGH"

    second = import_candidate_proposal(source, output_database=out)
    assert second.created is False and second.proposal_ref == ref
    assert _hashes(source) == before
    with closing(sqlite3.connect(out)) as conn:
        assert conn.execute("SELECT count(*) FROM handoff_proposal_draft").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM change_request").fetchone()[0] == 1
    store.connection.close()


def test_formal_lifecycle_accepts_original_evidence_and_reimport_detects_tamper(tmp_path: Path) -> None:
    source, ref, _ = _source(tmp_path)
    out = tmp_path / "formal.sqlite"
    imported = import_candidate_proposal(source, output_database=out)
    conn = sqlite3.connect(out)
    try:
        store = FormalProposalStore(conn, payload_root=imported.evidence_dir)
        lifecycle = ProposalLifecycleService(
            store, approval_role=lambda actor, _sub: {"qa": "quality", "ops": "operations"}.get(actor),
        )
        first = lifecycle.record_approval(ref, actor_id="qa", decision=ApprovalDecision.APPROVE)
        assert first.record.status is ProposalStatus.PENDING
        second = lifecycle.record_approval(ref, actor_id="ops", decision=ApprovalDecision.APPROVE)
        assert second.record.status is ProposalStatus.APPROVED
        conn.commit()
        # Re-import never rolls back later lifecycle history.
        replay = import_candidate_proposal(source, output_database=out)
        assert replay.created is False
        assert store.get(ref).status is ProposalStatus.APPROVED
    finally:
        conn.close()
    payload_path = Path(imported.manifest["formal"]["evidence"][0]["payload_ref"])
    payload_path.write_bytes(payload_path.read_bytes() + b" ")
    with pytest.raises(CandidateHandoffError, match="正文缺失、越界或摘要不符"):
        import_candidate_proposal(source, output_database=out)


def test_mock_or_tampered_source_is_refused_without_output(tmp_path: Path) -> None:
    mock_source, _, _ = _source(tmp_path / "mock", is_mock=True)
    with pytest.raises(CandidateHandoffError, match="真实在线"):
        import_candidate_proposal(mock_source, output_database=tmp_path / "never.sqlite")
    assert not (tmp_path / "never.sqlite").exists()

    source, ref, _ = _source(tmp_path / "tampered")
    with closing(sqlite3.connect(source / "proposals.sqlite3")) as conn, conn:
        conn.execute(
            "UPDATE change_proposal SET payload=replace(payload, 'candidate_depth\":10', 'candidate_depth\":11') "
            "WHERE proposal_ref=?", (ref,),
        )
    with pytest.raises(CandidateHandoffError, match="正文不一致"):
        import_candidate_proposal(source, output_database=tmp_path / "never2.sqlite")
    assert not (tmp_path / "never2.sqlite").exists()


def test_candidate_depth_proposal_is_not_executable_by_default_retrieval_executor(
    tmp_path: Path,
) -> None:
    """The legacy candidate proposal must stay out of the executable formal path."""
    config = tmp_path / "retrieval_config.json"
    config.write_text(
        json.dumps({
            "multi_hop_mode": "single_shot", "per_doc_dedup": False,
            "query_decomposition": False, "rerank_enabled": False, "retrieve_top_k": 5,
        }),
        encoding="utf-8",
    )
    router = build_change_executor_router(target_id="wiki_zh", retrieval_config_path=config)
    before = config.read_bytes()
    for validate_change in (False, True):
        capability = assess_proposal_capability(
            router, _submission(), validate_change=validate_change,
        )
        assert capability["supported"] is False
        assert "RETRIEVAL_CANDIDATE_DEPTH_UNSUPPORTED" in capability["codes"]
        assert "TARGET_SYSTEM_MISMATCH" in capability["codes"]
        assert "TARGET_COMPONENT_MISMATCH" in capability["codes"]
        assert capability["target_component"] == "candidate_bm25_retrieval"
        assert capability["registered_components"] == ["retrieval"]
    assert config.read_bytes() == before
    assert not config.with_name(config.name + ".operations.sqlite3").exists()
