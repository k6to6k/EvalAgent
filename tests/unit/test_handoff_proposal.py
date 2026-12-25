import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    DatasetRef,
    EvidenceRef,
    EvidenceSource,
    MetricResultStatus,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    RollbackStatus,
)
from openkb_eval.evolve import proposal_lifecycle, proposal_verification
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ImplementationReceipt,
    ImplementationRequest,
    ProposalLifecycleError,
    ProposalLifecycleService,
    RollbackReceipt,
)
from openkb_eval.evolve.proposal_store import (
    ProposalPersistenceError,
    ProposalSubmission,
    SqliteProposalStore,
)
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import (
    VerificationCycle,
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)

CODES = {"EV-01": "SIM-r1-EV-01"}


@pytest.fixture
def formal(tmp_path: Path) -> Iterator[FormalProposalStore]:
    conn = sqlite3.connect(tmp_path / "formal.sqlite")
    try:
        conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
        with conn:
            conn.execute(
                "INSERT INTO event (event_code, metric_code, metric_value, target_value, "
                "breach_value, breach_desc, level, created_at) "
                "VALUES ('EVENT', 'M-1', 0.6, 0.8, 0.2, 'mock drop', 'T2', '2026-12-04')",
            )
            conn.execute(
                "INSERT INTO evolution_loop (loop_code, event_id, level, trigger_desc, started_at) "
                "VALUES ('LOOP', 1, 'T2', 'mock', '2026-12-04')",
            )
            conn.execute(
                "INSERT INTO attribution_record (attribution_code,event_id,loop_id,status,"
                "root_cause_class,hypothesis,created_at) VALUES "
                "('ATTR',1,1,'SUFFICIENT_EVIDENCE','CONFIG','mock configuration','2026-12-04')",
            )
            conn.execute(
                "INSERT INTO evidence (evidence_code,evidence_type,title,detail,created_at) "
                "VALUES ('SIM-r1-EV-01','compare','mock evidence','mock','2026-12-04')",
            )
        yield FormalProposalStore(conn)
    finally:
        conn.close()


def _submission(
    proposal_id: str = "CP-01",
    risk: RiskLevel = RiskLevel.LOW,
    proposal_type: ProposalType = ProposalType.RETRIEVAL_CONFIG,
) -> ProposalSubmission:
    proposal = ChangeProposal(
        proposal_id=proposal_id,
        incident_ref="EVENT",
        attribution_ref="ATTR",
        proposal_type=proposal_type,
        target_component="search",
        change_content=ChangeContent(before={"setting": "one"}, after={"setting": "two"}),
        rationale="mock rationale",
        evidence_chain=["EV-01"],
        expected_gain="mock gain",
        rollback_plan="restore the simulated value",
        risk_level=risk,
    )
    return ProposalSubmission(
        run_id="SIM",
        round=1,
        target_id="target",
        recipe_id="RECIPE",
        is_mock=True,
        proposal=proposal,
        evidence=(EvidenceRef(
            evidence_id="EV-01",
            source=EvidenceSource.PROBE_RAW,
            locator="mock://probe/query",
            produced_by_step=1,
            is_mock=True,
        ),),
    )


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_draft_queue_replay_conflict_and_actual_foreign_keys(formal: FormalProposalStore) -> None:
    conn = formal.connection
    submission = _submission()
    formal.save_drafts(1, 1, [submission], evidence_codes=CODES)
    formal.save_drafts(1, 1, [submission], evidence_codes=CODES)
    assert _count(conn, "handoff_proposal_draft") == 1
    assert _count(conn, "change_request") == 0

    first = formal.enqueue([submission])[0]
    assert first.created and first.record is not None
    assert formal.get_event(first.record.event.event_ref) == first.record.event
    assert formal.list_for_run("SIM") == (first.record,)
    assert _count(conn, "handoff_proposal_queue") == 1
    assert _count(conn, "proposal_lifecycle_event") == 0
    body = conn.execute(
        "SELECT loop_id, attribution_id, status, evidence_chain_json FROM change_request",
    ).fetchone()
    assert body[:3] == (1, 1, "pending")
    assert json.loads(body[3]) == ["SIM-r1-EV-01"]
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()

    replay = formal.enqueue([submission])[0]
    assert not replay.created and replay.record == first.record
    altered = submission.model_copy(deep=True)
    altered.proposal.rationale = "different rationale"
    assert formal.enqueue([altered])[0].record is None
    with pytest.raises(ProposalPersistenceError, match="同一来源键"):
        formal.save_drafts(1, 1, [altered], evidence_codes=CODES)
    assert formal.get(first.record.proposal_ref) == first.record
    assert conn.in_transaction
    conn.rollback()
    assert _count(conn, "handoff_proposal_draft") == 0
    assert _count(conn, "change_request") == 0


def test_unbound_draft_is_rejected(formal: FormalProposalStore) -> None:
    submission = _submission()
    with pytest.raises(ProposalPersistenceError, match="归因轮次"):
        formal.save_drafts(
            1, 1, [submission.model_copy(update={"round": 2})], evidence_codes=CODES,
        )
    with pytest.raises(ProposalPersistenceError, match="行动证据"):
        formal.save_drafts(1, 1, [submission], evidence_codes={"EV-01": "missing"})
    assert _count(formal.connection, "handoff_proposal_draft") == 0
    with pytest.raises(ProposalPersistenceError, match="缺少归因阶段固定的正文"):
        formal.enqueue([submission])


def test_batch_failure_rolls_back_every_queue_write(formal: FormalProposalStore) -> None:
    conn = formal.connection
    submissions = [_submission(), _submission("CP-02")]
    formal.save_drafts(1, 1, submissions, evidence_codes=CODES)
    conn.commit()
    conn.execute(
        """CREATE TEMP TRIGGER reject_second BEFORE INSERT ON change_request
           WHEN NEW.title = 'CP-02' BEGIN SELECT RAISE(ABORT, 'mock failure'); END""",
    )
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE event SET summary = 'caller still in transaction'")
    with pytest.raises(ProposalPersistenceError, match="入队凭证"):
        formal.enqueue(submissions)
    assert conn.in_transaction
    assert _count(conn, "change_request") == _count(conn, "handoff_proposal_queue") == 0
    assert conn.execute("SELECT summary FROM event").fetchone()[0] == "caller still in transaction"


def test_high_risk_approval_partial_status_and_immutable_body(formal: FormalProposalStore) -> None:
    conn = formal.connection
    submission = _submission(risk=RiskLevel.HIGH)
    formal.save_drafts(1, 1, [submission], evidence_codes=CODES)
    queued = formal.enqueue([submission])[0].record
    assert queued is not None
    ref = queued.proposal_ref
    lifecycle = ProposalLifecycleService(
        cast(SqliteProposalStore, formal), approval_role=lambda actor, _: actor,
    )
    body_sql = (
        "SELECT change_content, reason, expected_benefit, rollback_plan, evidence_chain_json "
        "FROM change_request"
    )
    body = conn.execute(body_sql).fetchone()

    first = lifecycle.record_approval(ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
    assert first.record.status is ProposalStatus.PENDING
    assert conn.execute("SELECT status, current_approvals FROM change_request").fetchone() == (
        "partially_approved", 1,
    )
    replay = lifecycle.record_approval(ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
    assert not replay.created and replay.event == first.event
    with pytest.raises(ProposalLifecycleError, match="不同决定"):
        lifecycle.record_approval(
            ref, actor_id="reviewer", decision=ApprovalDecision.REJECT, reason="conflict",
        )
    second = lifecycle.record_approval(ref, actor_id="owner", decision=ApprovalDecision.APPROVE)
    assert second.record.status is ProposalStatus.APPROVED
    assert formal.get(ref) == second.record
    assert conn.execute(
        "SELECT approval_role, approver, decision FROM change_approval ORDER BY id",
    ).fetchall() == [("first", "reviewer", "approved"), ("second", "owner", "approved")]
    assert conn.execute(
        "SELECT event_type, prior_status, resulting_status "
        "FROM proposal_lifecycle_event ORDER BY id",
    ).fetchall() == [
        ("APPROVAL", "pending", "partially_approved"),
        ("APPROVAL", "partially_approved", "approved"),
    ]
    assert conn.execute(body_sql).fetchone() == body


def test_low_risk_defaults_to_single_signature(formal: FormalProposalStore) -> None:
    """低风险提案默认单签（高风险才双签；文件存储与标准库口径一致）。

    用非检索配置类型（EXTRACTION_CONFIG）验证「低风险单签」契约——retrieval_config
    已按 D-1 裁决整体判高风险双签，不在此用例覆盖。
    """
    submission = _submission(proposal_type=ProposalType.EXTRACTION_CONFIG)  # LOW risk
    formal.save_drafts(1, 1, [submission], evidence_codes=CODES)
    queued = formal.enqueue([submission])[0].record
    assert queued is not None
    lifecycle = ProposalLifecycleService(
        cast(SqliteProposalStore, formal), approval_role=lambda actor, _: actor,
    )
    first = lifecycle.record_approval(queued.proposal_ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
    assert first.record.status is ProposalStatus.APPROVED  # 低风险单签，一签即批


@pytest.mark.parametrize(
    ("decision", "status", "rejection", "approval_count"),
    [
        (ApprovalDecision.REJECT, "rejected", "mock reason", 1),
        (ApprovalDecision.DEFER, "DEFERRED", None, 0),
    ],
)
def test_rejected_and_deferred_proposal_projection(
    formal: FormalProposalStore, decision: ApprovalDecision, status: str, rejection: str | None,
    approval_count: int,
) -> None:
    submission = _submission()
    formal.save_drafts(1, 1, [submission], evidence_codes=CODES)
    queued = formal.enqueue([submission])[0].record
    assert queued is not None
    lifecycle = ProposalLifecycleService(
        cast(SqliteProposalStore, formal), approval_role=lambda actor, _: actor,
    )
    saved = lifecycle.record_approval(
        queued.proposal_ref, actor_id="reviewer", decision=decision, reason="mock reason",
    )
    assert formal.get(queued.proposal_ref) == saved.record
    assert formal.connection.execute(
        "SELECT status, reject_reason, current_approvals FROM change_request",
    ).fetchone() == (status, rejection, 0)
    assert _count(formal.connection, "change_approval") == approval_count


def test_lifecycle_retests_rollback_and_second_archive_conflict(
    formal: FormalProposalStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = formal.connection
    start = datetime.now(timezone.utc)
    now = start
    monkeypatch.setattr(proposal_lifecycle, "utcnow", lambda: now)
    monkeypatch.setattr(proposal_verification, "utcnow", lambda: now)
    submissions = [
        _submission(proposal_type=ProposalType.EXTRACTION_CONFIG),
        _submission("CP-02", proposal_type=ProposalType.EXTRACTION_CONFIG),
    ]
    formal.save_drafts(1, 1, submissions, evidence_codes=CODES)
    queued = [result.record for result in formal.enqueue(submissions)]
    first, second = queued
    assert first is not None and second is not None
    source = VerificationMetricBatch(
        task_id="source-task",
        batch_id="source-batch",
        scope=VerificationScope(
            target_id="target", adapter_id="adapter", track="mock",
            datasets=(DatasetRef(dataset_id="d", dataset_version="v1"),),
            sampling_ref="sample",
        ),
        system_version="v1",
        measured_at=start - timedelta(seconds=1),
        metrics=(VerificationMetricResult(
            metric_id="M-1", metric_version="v1", unit="rate", status=MetricResultStatus.MEASURABLE,
            value=0.6, sample_size=40, result_ref="mock://source/result",
        ),),
        is_mock=True,
    )

    def implementation(request: ImplementationRequest) -> ImplementationReceipt:
        return ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref=f"receipt:{request.proposal_ref}", status="APPLIED",
            before_version="v1", after_version="v2", effective_at=start,
        )

    def lookup(request: VerificationRequest) -> VerificationMetricBatch:
        return source.model_copy(update={
            "task_id": request.task_id, "batch_id": f"batch:{request.binding.request_id}",
            "system_version": "v2", "measured_at": now, "retest": request.binding,
        })

    service_store = cast(SqliteProposalStore, formal)
    lifecycle = ProposalLifecycleService(
        service_store,
        approval_role=lambda _, __: "reviewer",
        authorize_executor=lambda _, __: True,
        lookup_receipt=implementation,
        authorize_rollback=lambda _, __, ___: True,
        required_signatures=1,  # 本用例聚焦撤销复测，不验证会签人数
    )
    verification = ProposalVerificationService(
        service_store,
        authorize_verification=lambda _, __: True,
        authorize_judgment=lambda _, __: True,
        read_baseline=lambda _, __: source,
        submit_retest=lambda request: f"task:{request.binding.request_id}",
        lookup_retest=lookup,
    )
    cycles = [
        VerificationCycle(
            cycle_id=f"cycle-{offset}", starts_at=start + timedelta(seconds=offset),
            ends_at=start + timedelta(seconds=offset + 2),
        )
        for offset in (2, 4)
    ]
    applied = {}
    for record in (first, second):
        ref = record.proposal_ref
        lifecycle.record_approval(ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
        lifecycle.register_implementation_request(ref, actor_id="executor", request_id="impl")
        applied[ref] = lifecycle.refresh_implementation(ref, actor_id="executor", request_id="impl")
        verification.freeze_plan(
            ref, actor_id="reviewer", baseline_task_id=source.task_id,
            baseline_batch_id=source.batch_id, metric_ids=["M-1"],
        )
        verification.start_verification(ref, actor_id="reviewer", cycles=cycles)
    for cycle in cycles:
        now = cycle.starts_at + timedelta(seconds=1)
        for record in (first, second):
            verification.request_retest(
                record.proposal_ref, actor_id="reviewer", cycle_id=cycle.cycle_id,
            )
            verification.refresh_retest(
                record.proposal_ref, actor_id="reviewer", cycle_id=cycle.cycle_id,
            )
    now = cycles[-1].ends_at
    decision = verification.record_verdict(
        first.proposal_ref, actor_id="reviewer", verdict=ProposalStatus.CONFIRMED,
        reason="two mock retests",
    )
    replay = verification.record_verdict(
        first.proposal_ref, actor_id="reviewer", verdict=ProposalStatus.CONFIRMED,
        reason="two mock retests",
    )
    assert not replay.created and replay.event == decision.event
    count = _count(conn, "proposal_lifecycle_event")
    with pytest.raises(ProposalPersistenceError, match="每个进化循环"):
        verification.record_verdict(
            second.proposal_ref, actor_id="reviewer", verdict=ProposalStatus.CONFIRMED,
            reason="two mock retests",
        )
    assert _count(conn, "proposal_lifecycle_event") == count
    assert formal.get_archive(second.proposal_ref) is None
    assert conn.execute("SELECT status FROM change_request WHERE chg_code = ?", (
        second.proposal_ref,
    )).fetchone()[0] == "VERIFYING"

    receipt = RollbackReceipt(
        implementation_event_ref=applied[first.proposal_ref].event.event_ref,
        authorization_ref="mock-authorization", receipt_ref="mock-rollback",
        executor_id="executor", target_id="target", target_component="target",
        is_mock=True, status="SUCCEEDED", before_version="v2", after_version="v1", executed_at=now,
    )
    undone = lifecycle.record_rollback(first.proposal_ref, actor_id="executor", receipt=receipt)
    assert undone.record.rollback_status is RollbackStatus.SUCCEEDED
    assert undone.record.status is ProposalStatus.CONFIRMED
    replay_rollback = lifecycle.record_rollback(
        first.proposal_ref, actor_id="executor", receipt=receipt,
    )
    assert not replay_rollback.created and replay_rollback.event == undone.event
    assert conn.execute(
        "SELECT status, rollback_status FROM change_request WHERE chg_code = ?",
        (first.proposal_ref,),
    ).fetchone() == ("CONFIRMED", "ROLLED_BACK")
    assert _count(conn, "evolution_archive") == 1
    archive = formal.get_archive(first.proposal_ref)
    assert archive is not None and archive.verdict == decision.event
    assert conn.execute(
        "SELECT verdict, observation_start, observation_end, rollback_at FROM evolution_archive",
    ).fetchone() == (
        "gain_confirmed", cycles[0].starts_at.isoformat(),
        cycles[-1].ends_at.isoformat(), now.isoformat(),
    )
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
