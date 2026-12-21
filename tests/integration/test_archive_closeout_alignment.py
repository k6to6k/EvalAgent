"""Same-db formal governance alignment for event closeout and archive views.

Covers the P1/R9-R10 gap on isolated tmp SQLite:
(a) pending/no-archive ack rejects with a concrete reason;
(b) a real VERIFICATION OBSERVATION batch + rollback_recovery_archive (never gain)
    still rejects closeout and is shown as a separate recovery record;
(c) a real gain CONFIRMED lifecycle with two comparable observation cycles maps
    its OBSERVATION batch to a completed management RUN, backfills
    verification_run_id and closes the event; gain/recovery/verification are
    visibly distinct in /evolution/archive and reports;
(d) deleting the management evolution_archive (no gain archive) does not bypass
    the gate even when a real completed retest RUN / verification_run_id exists.

The service is the real ``FormalManagementService`` (same-db
``FormalProposalStore``) driven through public lifecycle/verification services.
No external service, no network, no credentials.
"""
from __future__ import annotations

import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_WORKTREE = Path(__file__).resolve().parents[2]
for _entry in (_WORKTREE / "src", _WORKTREE):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from formal_server import FormalManagementService  # noqa: E402
from openkb_eval.agent_core.agent_settings import Approver  # noqa: E402
from openkb_eval.agent_core.models import (  # noqa: E402
    ChangeContent,
    ChangeProposal,
    DatasetRef,
    EvidenceRef,
    EvidenceSource,
    MetricResultStatus,
    ProposalStatus,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve import context as evolve_context  # noqa: E402
from openkb_eval.evolve import proposal_lifecycle, proposal_store, proposal_verification  # noqa: E402
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.management.common import ApiError, RequestMeta  # noqa: E402
from openkb_eval.evolve.management.service import ManagementService  # noqa: E402
from openkb_eval.evolve.proposal_lifecycle import (  # noqa: E402
    ApprovalDecision,
    ImplementationReceipt,
    ProposalLifecycleError,
    ProposalLifecycleService,
    RollbackReceipt,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission  # noqa: E402
from openkb_eval.evolve.proposal_verification import ProposalVerificationService  # noqa: E402
from openkb_eval.evolve.verification_metric import (  # noqa: E402
    GainThreshold,
    VerificationCycle,
    VerificationGainPolicy,
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)

TARGET_ID = "wiki_zh"
ADAPTER_CODE = "ADP-ALIGN"
METRIC = "recall_in_domain"
DATASET = "QA-ALIGN"
BEFORE = "sha256:before-align"
AFTER = "sha256:after-align"
EVENT_CODE = "EVT-ALIGN-1"
REPORT_CODE = "R5-ALIGN"
ROSTER = ApprovalRoster((
    Approver("reviewer_a", "quality"),
    Approver("reviewer_b", "operations"),
))


def _meta() -> RequestMeta:
    return RequestMeta()


def _scope() -> VerificationScope:
    return VerificationScope(
        target_id=TARGET_ID, adapter_id=ADAPTER_CODE, track="PRIVATE",
        datasets=(DatasetRef(dataset_id=DATASET, dataset_version="v1"),),
        sampling_ref="all",
    )


def _metric(*, value: float, batch_id: str, run_code: str, task_id: str) -> VerificationMetricResult:
    return VerificationMetricResult(
        metric_id=METRIC, metric_version="registry-v1:policy-v1", unit="ratio",
        status=MetricResultStatus.MEASURABLE, value=value, sample_size=252,
        result_ref=f"report-store://{batch_id}/{METRIC}?run={run_code}&task={task_id}",
        dataset_id=DATASET,
    )


def _baseline_batch(base: datetime) -> VerificationMetricBatch:
    return VerificationMetricBatch(
        task_id="BASE-TASK", batch_id="BATCH-ALIGN-BASE", scope=_scope(),
        measured_at=base - timedelta(days=1), system_version=BEFORE, is_mock=False,
        metrics=(_metric(
            value=0.80, batch_id="BATCH-ALIGN-BASE",
            run_code="RUN-ALIGN-BASE", task_id="BASE-TASK",
        ),),
    )


class _Provider:
    """Deterministic local metric provider; no network or external service."""

    def __init__(self, baseline: VerificationMetricBatch, clock: dict[str, datetime]) -> None:
        self.baseline = baseline
        self.clock = clock

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None:
        if (task_id, batch_id) == (self.baseline.task_id, self.baseline.batch_id):
            return self.baseline
        return None

    def submit(self, request: VerificationRequest) -> str:
        return f"TASK-{request.binding.cycle_id}"

    def lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        cycle_id = request.binding.cycle_id
        task_id = request.task_id or f"TASK-{cycle_id}"
        if cycle_id.startswith("rollback:"):
            batch_id, run_code, value = "RETEST-ALIGN-BATCH", "RUN-ALIGN-RESTORE", 0.80
        else:
            batch_id = f"RETEST-GAIN-{cycle_id}"
            run_code, value = batch_id, 0.88
        return VerificationMetricBatch(
            task_id=task_id, batch_id=batch_id, scope=request.scope,
            measured_at=self.clock["now"], system_version=request.system_version,
            is_mock=False, retest=request.binding,
            metrics=(_metric(value=value, batch_id=batch_id, run_code=run_code, task_id=task_id),),
        )


def _submission() -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-ALIGN-BASE", round=1, target_id=TARGET_ID, recipe_id="RCP-ALIGN",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id="PROP-ALIGN", incident_ref=EVENT_CODE, attribution_ref="ATTR-ALIGN",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component=f"{TARGET_ID}.retrieval",
            change_content=ChangeContent(before={"retrieve_top_k": 5}, after={"retrieve_top_k": 8}),
            rationale="closeout alignment: retrieval top-k tweak",
            evidence_chain=["EV-01"], expected_gain="+8pp recall",
            rollback_plan="restore retrieve_top_k=5", risk_level=RiskLevel.MEDIUM,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="report-store://BATCH-ALIGN-BASE/recall_in_domain?run=RUN-ALIGN-BASE",
            supports="real baseline batch", produced_by_step=1, is_mock=False,
        ),),
    )


class _Harness:
    def __init__(self, root: Path, clock: dict[str, datetime]) -> None:
        self.root = root
        self.clock = clock
        self.base = clock["now"]
        def _execute_rollback(request):
            return RollbackReceipt(
                implementation_event_ref=request.implementation_event_ref,
                authorization_ref=request.authorization_ref,
                receipt_ref="ROLLBACK-ALIGN", executor_id=request.executor_id,
                target_id=request.target_id, target_component=request.target_component,
                is_mock=request.is_mock, status="SUCCEEDED",
                before_version=request.before_version,
                after_version=request.restore_version,
                executed_at=clock["now"], request_id=request.request_id,
            )

        self.service = FormalManagementService(
            root / "formal.sqlite", roster=ROSTER,
            router=SimpleNamespace(
                lookup_implementation=lambda *_a, **_k: None,
                lookup_rollback=lambda *_a, **_k: None,
                execute_rollback=_execute_rollback,
            ),
            evidence_dir=root / "evidence",
        )
        self.store = self.service._formal_store
        self.conn = self.service.connection
        self.baseline = _baseline_batch(self.base)
        self.provider = _Provider(self.baseline, clock)
        self._seed()
        self._enqueue()
        self.lifecycle = ProposalLifecycleService(
            self.store, approval_role=ROSTER.role_of,
            authorize_executor=lambda actor, _sub: actor == "executor",
            authorize_rollback=lambda *_a: True,
            authorize_rollback_request=lambda *_a: True,
            lookup_receipt=self._receipt_for,
        )
        self.verification = ProposalVerificationService(
            self.store,
            authorize_verification=lambda *_a: True,
            authorize_judgment=lambda *_a: True,
            read_baseline=self.provider.read_baseline,
            submit_retest=self.provider.submit,
            lookup_retest=self.provider.lookup,
        )

    def close(self) -> None:
        self.service.close()

    def _receipt_for(self, request):
        return ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref="IMPL-ALIGN", status="APPLIED", before_version=BEFORE,
            after_version=AFTER, effective_at=self.base,
        )

    def _seed(self) -> None:
        ts = self.base.isoformat()
        c = self.conn
        c.execute(
            "INSERT INTO system(system_code,name,operator,created_at,updated_at) VALUES (?,?,?,?,?)",
            ("SYS-ALIGN", "对齐测试系统", "operator", ts, ts),
        )
        c.execute(
            "INSERT INTO adapter(adapter_code,system_id,name,mode,endpoint,probes_available,"
            "negotiation_status,operator,created_at,updated_at,status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ADAPTER_CODE, 1, "对齐适配器", "blackbox", "https://local.invalid", '["query"]',
             "done", "operator", ts, ts, "active"),
        )
        self.original_run_id = int(c.execute(
            "INSERT INTO run(run_code,adapter_id,adapter_code_snapshot,adapter_name_snapshot,"
            "level,trigger_mode,status,created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            ("RUN-ALIGN-BASE", 1, ADAPTER_CODE, "对齐适配器", "T2", "manual", "completed", ts),
        ).fetchone()[0])
        self.event_id = int(c.execute(
            "INSERT INTO event(event_code,metric_code,adapter_id,run_id,metric_value,target_value,"
            "breach_value,breach_desc,level,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
            (EVENT_CODE, METRIC, 1, self.original_run_id, 0.80, 0.90, 0.10,
             "recall below target", "T2", "analyzing", ts),
        ).fetchone()[0])
        self.loop_id = int(c.execute(
            "INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,stage,stage_status,"
            "started_at) VALUES (?,?,?,?,?,?,?) RETURNING id",
            ("LOOP-ALIGN", self.event_id, "T2", "closeout alignment", 5, "waiting_approval", ts),
        ).fetchone()[0])
        self.attribution_id = int(c.execute(
            "INSERT INTO attribution_record(attribution_code,event_id,loop_id,round,status,"
            "root_cause_class,hypothesis,created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            ("ATTR-ALIGN", self.event_id, self.loop_id, 1, "SUFFICIENT_EVIDENCE",
             "CONFIG", "retrieval configuration drift", ts),
        ).fetchone()[0])
        c.execute(
            "INSERT INTO evidence(evidence_code,evidence_type,title,detail,created_at) "
            "VALUES (?,?,?,?,?)",
            ("ALIGN-r1-EV-01", "metric", "alignment baseline", "real baseline batch", ts),
        )
        c.execute(
            "INSERT INTO report(report_code,report_type,title,period,adapter_id,run_id,verdict,"
            "summary,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (REPORT_CODE, "R5", "对齐报告", "2026-W51", 1, self.original_run_id,
             "red", "recall below target", "published", ts),
        )
        c.commit()

    def _enqueue(self) -> None:
        submission = _submission()
        self.store.save_drafts(
            self.loop_id, self.attribution_id, [submission],
            evidence_codes={"EV-01": "ALIGN-r1-EV-01"},
        )
        queued = self.store.enqueue([submission])[0].record
        assert queued is not None
        self.ref = queued.proposal_ref
        self.conn.commit()

    def insert_run(self, run_code: str, *, status: str = "completed") -> int:
        row = self.conn.execute(
            "INSERT INTO run(run_code,adapter_id,adapter_code_snapshot,adapter_name_snapshot,"
            "level,trigger_mode,status,created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            (run_code, 1, ADAPTER_CODE, "对齐适配器", "T2", "manual", status,
             self.base.isoformat()),
        ).fetchone()
        self.conn.commit()
        return int(row[0])

    def approve_and_apply(self) -> None:
        """Sign the retrieval-config proposal with two distinct roles, then apply.

        D-1 (`risk-policy-v3`) classifies every retrieval_config proposal as
        HIGH, so one signature must never make it executable.
        """
        self.clock["now"] = self.base
        first = self.lifecycle.record_approval(
            self.ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
        )
        self.conn.commit()
        assert first.record.status is ProposalStatus.PENDING
        second = self.lifecycle.record_approval(
            self.ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
        )
        self.conn.commit()
        assert second.record.status is ProposalStatus.APPROVED
        self.lifecycle.register_implementation_request(
            self.ref, actor_id="executor", request_id="impl-align",
        )
        self.conn.commit()
        applied = self.lifecycle.refresh_implementation(
            self.ref, actor_id="executor", request_id="impl-align",
        )
        self.conn.commit()
        assert applied.record.status is ProposalStatus.APPLIED

    def freeze_plan(self) -> None:
        self.clock["now"] = self.base + timedelta(seconds=1)
        self.verification.freeze_plan(
            self.ref, actor_id="reviewer_a",
            baseline_task_id=self.baseline.task_id,
            baseline_batch_id=self.baseline.batch_id,
            metric_ids=[METRIC],
            gain_policy=VerificationGainPolicy(
                thresholds=(GainThreshold(metric_id=METRIC, direction="increase", min_delta=0.01),),
                observation_periods=2,
            ),
        )
        self.conn.commit()


@contextmanager
def _harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = {"now": datetime.now(timezone.utc) + timedelta(seconds=30)}

    def now() -> datetime:
        return state["now"]

    for module in (proposal_lifecycle, proposal_store, proposal_verification, evolve_context):
        monkeypatch.setattr(module, "utcnow", now)
    harness = _Harness(tmp_path / "align", state)
    try:
        yield harness
    finally:
        harness.close()


def _drive_two_cycles(h: _Harness) -> tuple[VerificationCycle, VerificationCycle]:
    """Drive the real formal lifecycle through two comparable observation cycles."""
    h.approve_and_apply()
    h.freeze_plan()
    cycles = (
        VerificationCycle(cycle_id="cycle-1", starts_at=h.base + timedelta(seconds=10),
                          ends_at=h.base + timedelta(seconds=20)),
        VerificationCycle(cycle_id="cycle-2", starts_at=h.base + timedelta(seconds=20),
                          ends_at=h.base + timedelta(seconds=30)),
    )
    h.clock["now"] = h.base + timedelta(seconds=2)
    h.verification.start_verification(h.ref, actor_id="reviewer_a", cycles=cycles)
    h.conn.commit()
    for cycle in cycles:
        h.insert_run(f"RETEST-GAIN-{cycle.cycle_id}")
        h.clock["now"] = cycle.starts_at + timedelta(seconds=1)
        h.verification.request_retest(h.ref, actor_id="reviewer_a", cycle_id=cycle.cycle_id)
        h.conn.commit()
        h.clock["now"] = cycle.starts_at + timedelta(seconds=2)
        observed = h.verification.refresh_retest(
            h.ref, actor_id="reviewer_a", cycle_id=cycle.cycle_id,
        )
        h.conn.commit()
        assert (observed.event.detail or {}).get("issues") == []
    return cycles


def _confirm_gain(h: _Harness) -> tuple[VerificationCycle, VerificationCycle]:
    """Drive the real formal lifecycle to a two-cycle CONFIRMED gain archive."""
    cycles = _drive_two_cycles(h)
    h.clock["now"] = cycles[-1].ends_at + timedelta(seconds=1)
    decided = h.verification.record_verdict(
        h.ref, actor_id="reviewer_a", verdict=ProposalStatus.CONFIRMED,
        reason="two comparable real observation cycles",
    )
    h.conn.commit()
    assert decided.event.resulting_status == ProposalStatus.CONFIRMED.value
    assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 1
    return cycles


def _falsify_gain(h: _Harness) -> tuple[VerificationCycle, VerificationCycle]:
    """Drive the real formal lifecycle to a two-cycle EXPIRED/falsified archive."""
    cycles = _drive_two_cycles(h)
    h.clock["now"] = cycles[-1].ends_at + timedelta(seconds=1)
    decided = h.verification.record_verdict(
        h.ref, actor_id="reviewer_a", verdict=ProposalStatus.EXPIRED,
        reason="two comparable observation cycles did not meet the gain target",
    )
    h.conn.commit()
    assert decided.event.resulting_status == ProposalStatus.EXPIRED.value
    row = h.conn.execute(
        "SELECT verdict, closed_at FROM evolution_archive WHERE proposal_id = "
        "(SELECT id FROM change_request WHERE chg_code = ?)", (h.ref,),
    ).fetchone()
    assert row is not None and row["verdict"] == "falsified"
    return cycles


def _archive_recovery(h: _Harness) -> dict:
    """Drive APPLIED -> rollback -> real OBSERVATION -> recovery archive (not gain)."""
    h.approve_and_apply()
    h.freeze_plan()
    h.clock["now"] = h.base + timedelta(seconds=2)
    registered = h.lifecycle.register_rollback_request(
        h.ref, actor_id="executor", request_id="revoke-align",
        authorization_ref=f"change-request:{h.ref}", reason="撤销后恢复复测",
    )
    h.conn.commit()
    request = registered.event.detail["request"]
    rollback = h.lifecycle.record_rollback(
        h.ref, actor_id="executor",
        receipt=RollbackReceipt(
            implementation_event_ref=request["implementation_event_ref"],
            authorization_ref=request["authorization_ref"], receipt_ref="ROLLBACK-ALIGN",
            executor_id="executor", target_id=TARGET_ID,
            target_component=request["target_component"], is_mock=False,
            status="SUCCEEDED", before_version=AFTER, after_version=BEFORE,
            executed_at=h.clock["now"], request_id="revoke-align",
        ),
    )
    h.conn.commit()
    h.clock["now"] = h.base + timedelta(seconds=3)
    retest = h.verification.request_rollback_retest(
        h.ref, actor_id="executor", rollback_ref=rollback.event.event_ref,
        window=timedelta(hours=1), reason="撤销后恢复复测",
    )
    h.conn.commit()
    h.clock["now"] = h.base + timedelta(seconds=4)
    observed = h.verification.refresh_retest(
        h.ref, actor_id="executor", cycle_id=retest.cycle.cycle_id,
    )
    h.conn.commit()
    detail = observed.event.detail or {}
    assert detail.get("phase") == "OBSERVATION" and detail.get("issues") == []
    batch = detail["batch"]
    assert batch["batch_id"] == "RETEST-ALIGN-BATCH"
    archive = h.store.record_rollback_closeout(
        h.ref, cycle_id=retest.cycle.cycle_id, rollback_ref=rollback.event.event_ref,
        batch=batch, source_run_id="RUN-ALIGN-RESTORE",
    )
    h.conn.commit()
    assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 0
    assert h.conn.execute("SELECT COUNT(*) FROM rollback_recovery_archive").fetchone()[0] == 1
    return archive


def test_ack_rejects_pending_proposal_without_any_real_retest(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        assert "收益确认" in caught.value.message and "未完成" in caught.value.message
        row = h.conn.execute(
            "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", None, None)
        assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 0


def test_partial_retrieval_signature_cannot_apply_archive_or_close(tmp_path, monkeypatch):
    """D-1 boundary: retrieval_config is HIGH; one signature changes nothing."""
    with _harness(tmp_path, monkeypatch) as h:
        h.clock["now"] = h.base
        first = h.lifecycle.record_approval(
            h.ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
        )
        h.conn.commit()
        assert first.record.status is ProposalStatus.PENDING
        row = h.conn.execute(
            "SELECT status, current_approvals, required_approvals "
            "FROM change_request WHERE chg_code = ?",
            (h.ref,),
        ).fetchone()
        assert tuple(row) == ("partially_approved", 1, 2)
        assert h.conn.execute(
            "SELECT COUNT(*) FROM handoff_proposal_event_detail d "
            "JOIN proposal_lifecycle_event e ON e.id = d.event_id "
            "WHERE e.event_type = 'IMPLEMENTATION'",
        ).fetchone()[0] == 0

        # One signature is not an approved order: the executor cannot register
        # implementation, and no target/retest/archive can be produced.
        with pytest.raises(ProposalLifecycleError) as caught:
            h.lifecycle.register_implementation_request(
                h.ref, actor_id="executor", request_id="impl-after-one-signature",
            )
        assert caught.value.error_code == "PROPOSAL_STATE_CONFLICT"
        with pytest.raises(ApiError) as close_caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert close_caught.value.code == 2041 and close_caught.value.http_status == 409
        assert "partially_approved" in close_caught.value.message
        assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 0
        if h.service._table_exists("rollback_recovery_archive"):
            assert h.conn.execute(
                "SELECT COUNT(*) FROM rollback_recovery_archive"
            ).fetchone()[0] == 0
        event_row = h.conn.execute(
            "SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(event_row) == ("analyzing", None, None)

        # Only the distinct second role makes the order executable.
        second = h.lifecycle.record_approval(
            h.ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
        )
        h.conn.commit()
        assert second.record.status is ProposalStatus.APPROVED
        row = h.conn.execute(
            "SELECT status, current_approvals, required_approvals "
            "FROM change_request WHERE chg_code = ?",
            (h.ref,),
        ).fetchone()
        assert tuple(row) == ("approved", 2, 2)


def test_bare_management_service_cannot_bypass_formal_closeout_gate(tmp_path, monkeypatch):
    """A bare legacy service must not bypass the strict gate on a formal DB."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        retest_run_id = int(h.conn.execute(
            "SELECT id FROM run WHERE run_code = ?", ("RETEST-GAIN-cycle-2",),
        ).fetchone()[0])
        # These are exactly the facts the legacy closeout path used to accept
        # (CONFIRMED change + evolution_archive + completed non-original RUN).
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?",
            (retest_run_id, h.event_id),
        )
        h.conn.commit()

        bare = ManagementService(h.service.database)
        try:
            with pytest.raises(ApiError) as caught:
                bare.ack_event(EVENT_CODE, {"action": "close"}, _meta())
            assert caught.value.code == 2041 and caught.value.http_status == 409
            assert "FormalProposalStore" in caught.value.message
            assert "旧兼容路径" in caught.value.message
            row = bare.connection.execute(
                "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
                (h.event_id,),
            ).fetchone()
            assert tuple(row) == ("analyzing", retest_run_id, None)
        finally:
            bare.close()


def test_ack_rejects_rollback_recovery_only_and_archive_shows_it_separately(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _archive_recovery(h)
        restore_run_id = h.insert_run("RUN-ALIGN-RESTORE")
        # A real, completed, non-original retest RUN / verification_run_id exists,
        # but the only archive is rollback recovery, never a gain confirmation.
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?",
            (restore_run_id, h.event_id),
        )
        h.conn.commit()
        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        assert "rollback_recovery_archive" in caught.value.message
        assert "不等同收益确认" in caught.value.message
        row = h.conn.execute(
            "SELECT status, verification_run_id FROM event WHERE id = ?", (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", restore_run_id)

        archive = h.service.evolution_archive({}, _meta()).body["data"]
        assert archive["items"] == []
        assert archive["summary"]["closed"] == 0
        assert archive["summary"]["rollback_recovery_archives"] == 1
        assert archive["summary"]["verification_records"] == 0
        assert archive["verification_records"] == []
        recovery = archive["rollback_recovery_archives"]
        assert len(recovery) == 1
        entry = recovery[0]
        assert entry["record_type"] == "rollback_recovery_archive"
        assert entry["kind"] == "rollback_recovery_not_gain"
        assert entry["is_gain_confirmation"] is False
        assert entry["proposal_ref"] == h.ref
        assert entry["loop_id"] == f"#{h.loop_id}"
        assert entry["batch_id"] == "RETEST-ALIGN-BATCH"
        assert entry["task_id"] == f"TASK-{entry['cycle_id']}"
        assert entry["source_run_id"] == "RUN-ALIGN-RESTORE"
        assert entry["verdict"] == "recovery_verified"
        assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 0

        report = h.service.get_report(REPORT_CODE, _meta()).body["data"]
        # The report still reflects the externally supplied retest run, but the
        # event is not closed and the formal context contains only recovery data.
        assert report["verification"]["run_id"] == "RUN-ALIGN-RESTORE"
        assert report["verification"]["closed_at"] is None
        context = report["formal_archive"]
        assert context["gain_archive"] is None
        assert context["verification_records"] == []
        assert [item["record_type"] for item in context["rollback_recovery_archives"]] == [
            "rollback_recovery_archive"
        ]


def test_ack_backfills_real_run_from_confirmed_gain_observations(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        before = h.conn.execute(
            "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(before) == ("analyzing", None, None)
        expected_run_id = int(h.conn.execute(
            "SELECT id FROM run WHERE run_code = ?", ("RETEST-GAIN-cycle-2",),
        ).fetchone()[0])

        result = h.service.ack_event(EVENT_CODE, {"action": "close", "note": "收益确认"}, _meta())
        assert result.http_status == 200
        data = result.body["data"]
        assert data["status"] == "closed"
        assert data["verification_run_id"] == expected_run_id
        row = h.conn.execute(
            "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert row["status"] == "closed" and row["closed_at"]
        assert row["verification_run_id"] == expected_run_id
        loop = h.conn.execute(
            "SELECT stage_status FROM evolution_loop WHERE id = ?", (h.loop_id,),
        ).fetchone()
        assert loop["stage_status"] == "done"

        archive = h.service.evolution_archive({}, _meta()).body["data"]
        assert archive["summary"]["closed"] == 1
        assert archive["summary"]["gain_archives"] == 1
        assert archive["summary"]["rollback_recovery_archives"] == 0
        assert archive["summary"]["verification_records"] == 1
        assert archive["rollback_recovery_archives"] == []
        gain = archive["items"][0]
        assert gain["record_type"] == "gain_archive"
        assert gain["kind"] == "evolution_archive"
        assert gain["is_gain_confirmation"] is True
        assert gain["verdict_code"] == "gain_confirmed"
        assert gain["loop_id"] == f"#{h.loop_id}"
        records = archive["verification_records"]
        assert len(records) == 1
        record = records[0]
        assert record["record_type"] == "verification_record"
        assert record["kind"] == "formal_verification"
        assert record["status"] == "CONFIRMED"
        assert record["archive_verdict"] == "gain_confirmed"
        assert record["is_gain_confirmation"] is True
        assert record["proposal_ref"] == h.ref
        assert record["loop_id"] == f"#{h.loop_id}"
        assert record["batch_ids"] == ["RETEST-GAIN-cycle-1", "RETEST-GAIN-cycle-2"]
        if h.service._table_exists("rollback_recovery_archive"):
            assert h.conn.execute(
                "SELECT COUNT(*) FROM rollback_recovery_archive"
            ).fetchone()[0] == 0

        report = h.service.get_report(REPORT_CODE, _meta()).body["data"]
        assert report["verification"]["run_id"] == "RETEST-GAIN-cycle-2"
        context = report["formal_archive"]
        assert context["gain_archive"]["record_type"] == "gain_archive"
        assert context["gain_archive"]["is_gain_confirmation"] is True
        assert context["gain_archive"]["proposal_ref"] == h.ref
        assert context["rollback_recovery_archives"] == []
        assert [item["record_type"] for item in context["verification_records"]] == [
            "verification_record"
        ]


def test_missing_management_gain_archive_no_longer_bypasses_with_completed_run(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        retest_run_id = int(h.conn.execute(
            "SELECT id FROM run WHERE run_code = ?", ("RETEST-GAIN-cycle-2",),
        ).fetchone()[0])
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (retest_run_id, h.event_id),
        )
        # Remove only the management-DB gain archive while the formal proposal is
        # still CONFIRMED and the real completed retest RUN is linked.
        h.conn.execute("DELETE FROM evolution_archive")
        h.conn.commit()
        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        assert "CONFIRMED" in caught.value.message and "evolution_archive" in caught.value.message
        row = h.conn.execute(
            "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", retest_run_id, None)

        archive = h.service.evolution_archive({}, _meta()).body["data"]
        assert archive["items"] == [] and archive["summary"]["closed"] == 0
        # Formal confirmation is still visible, but never mislabelled as an
        # archived gain when its evolution_archive row is absent.
        records = archive["verification_records"]
        assert len(records) == 1
        assert records[0]["status"] == "CONFIRMED"
        assert records[0]["archive_verdict"] is None
        assert records[0]["is_gain_confirmation"] is False
        assert records[0]["archive_ref"] is None


def test_same_db_formal_reopen_is_committed_and_visible_to_another_connection(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        # The reopen helper must resolve the event through the same-db formal
        # queue and its write must be committed by the caller's transaction.
        with h.service._write_transaction():
            h.service._reopen_event(h.ref)
        other = sqlite3.connect(h.service.database)
        try:
            row = other.execute(
                "SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
                (h.event_id,),
            ).fetchone()
        finally:
            other.close()
        assert tuple(row) == ("analyzing", None, None)


def test_formal_revoke_reopens_closed_event_and_marks_gain_rolled_back(
    tmp_path, monkeypatch,
):
    """A real formal revoke must undo the closeout state and active-gain label."""
    meta = RequestMeta(user="reviewer_a", role="operator")
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        closed = h.conn.execute(
            "SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert closed["status"] == "closed" and closed["closed_at"] is not None
        assert closed["verification_run_id"] is not None

        revoked = h.service.revoke_change_request(
            h.ref, {"reason": "post-closeout rollback"}, meta,
        ).body["data"]
        assert revoked["status"] == "SUCCEEDED"
        assert revoked["retest_state"] == "NOT_CONFIGURED"
        reopened = h.conn.execute(
            "SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(reopened) == ("analyzing", None, None)

        archive = h.service.evolution_archive({}, meta).body["data"]
        assert archive["items"][0]["verdict_code"] == "gain_confirmed"
        assert archive["items"][0]["is_rolled_back"] is True
        assert archive["items"][0]["is_gain_confirmation"] is False
        assert archive["summary"]["gain_archives"] == 0
        assert archive["summary"]["rolled_back_gain_archives"] == 1
        assert archive["summary"]["archive_total"] == 1
        records = archive["verification_records"]
        assert len(records) == 1
        assert records[0]["rollback_status"] == "ROLLED_BACK"
        assert records[0]["is_gain_confirmation"] is False
        assert records[0]["is_rolled_back"] is True

        # A rolled-back gain no longer satisfies the closeout gate; the replay
        # must be rejected rather than returning the old "already closed" 200.
        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        row = h.conn.execute(
            "SELECT status, closed_at, verification_run_id FROM event WHERE id = ?",
            (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", None, None)


def test_falsified_gain_is_archived_but_never_counted_or_labelled_as_gain(
    tmp_path, monkeypatch,
):
    """EXPIRED/falsified is an archive verdict, not a gain confirmation or close."""
    with _harness(tmp_path, monkeypatch) as h:
        _falsify_gain(h)
        archive = h.service.evolution_archive({}, _meta()).body["data"]
        assert archive["summary"]["closed"] == 1
        assert archive["summary"]["falsified"] == 1
        assert archive["summary"]["falsified_archives"] == 1
        assert archive["summary"]["gain_archives"] == 0
        assert archive["summary"]["rolled_back_gain_archives"] == 0
        assert archive["summary"]["archive_total"] == 1
        assert archive["summary"]["cumulative_gain_pp"] == 0
        item = archive["items"][0]
        assert item["record_type"] == "falsified_archive"
        assert item["verdict_code"] == "falsified"
        assert item["is_gain_confirmation"] is False
        assert item["is_rolled_back"] is False
        records = archive["verification_records"]
        assert len(records) == 1
        assert records[0]["status"] == "EXPIRED"
        assert records[0]["archive_verdict"] == "falsified"
        assert records[0]["is_gain_confirmation"] is False

        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        assert "falsified" in caught.value.message
        row = h.conn.execute(
            "SELECT status, closed_at FROM event WHERE id = ?", (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", None)
