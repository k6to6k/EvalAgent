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
    the gate even when a real completed retest RUN / verification_run_id exists;
(e) P0-3 closeout RUN binding: every locked observation cycle must uniquely map
    its batch/task/result_ref to a completed, non-deleted, same-adapter,
    non-original verification RUN of *this* proposal; the final cycle's RUN is
    the only closeout target.  Unmapped batches, mismatched or earlier-cycle
    backfill, two RUN candidates, wrong batch/task/run locators, reused
    batches, cross-order/cross-proposal RUNs and bare ``run_code == batch_id``
    are rejected with event/ack/archive/loop evidence unchanged;
(f) only two authoritative equivalences may replace the direct locator RUN:
    ``management_run_meta.request_id == sync-report-store:<batch_id>`` (with
    ``run_code == batch_id``) or a report-store projection run
    (``openkb-eval->agent-shared-v1.3`` caliber);
(g) duplicate closeout stays idempotent without rebinding; closed formal
    replay re-validates the binding; revoke clears stale backfill and reopens;
    a new confirmed proposal after rollback binds only its own new cycles/RUNs
    while the old gain remains separately counted as rolled back.

The service is the real ``FormalManagementService`` (same-db
``FormalProposalStore``) driven through public lifecycle/verification services.
No external service, no network, no credentials.
"""
from __future__ import annotations

import json
import re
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
        #: 复测批次/管理 RUN 前缀；撤销后新提案可切换前缀以模拟新的真实复测批次。
        self.prefix = "RETEST-GAIN"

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
            batch_id = f"{self.prefix}-{cycle_id}"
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
        h.insert_run(f"{h.provider.prefix}-{cycle.cycle_id}")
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


def _confirm_gain(
    h: _Harness, *, expected_archives: int = 1,
) -> tuple[VerificationCycle, VerificationCycle]:
    """Drive the real formal lifecycle to a two-cycle CONFIRMED gain archive."""
    cycles = _drive_two_cycles(h)
    h.clock["now"] = cycles[-1].ends_at + timedelta(seconds=1)
    decided = h.verification.record_verdict(
        h.ref, actor_id="reviewer_a", verdict=ProposalStatus.CONFIRMED,
        reason="two comparable real observation cycles",
    )
    h.conn.commit()
    assert decided.event.resulting_status == ProposalStatus.CONFIRMED.value
    assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == expected_archives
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


# -- closeout RUN binding helpers (P0-3) -------------------------------------


def _event_state(h: _Harness) -> tuple:
    row = h.conn.execute(
        "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?", (h.event_id,),
    ).fetchone()
    return tuple(row)


def _ack_state(h: _Harness) -> tuple[list[tuple], list[tuple], list[tuple]]:
    acks = [tuple(row) for row in h.conn.execute(
        "SELECT event_id, note, acked_at, actor FROM management_event_ack ORDER BY event_id"
    )]
    archives = [tuple(row) for row in h.conn.execute(
        "SELECT id, loop_id, proposal_id, verdict, rollback_at, closed_at "
        "FROM evolution_archive ORDER BY id"
    )]
    loops = [tuple(row) for row in h.conn.execute(
        "SELECT id, stage_status FROM evolution_loop ORDER BY id"
    )]
    return acks, archives, loops


def _run_id_by_code(h: _Harness, run_code: str) -> int:
    row = h.conn.execute("SELECT id FROM run WHERE run_code = ?", (run_code,)).fetchone()
    assert row is not None, f"missing run {run_code}"
    return int(row[0])


def _observation_details(h: _Harness) -> list[tuple[int, dict]]:
    rows = h.conn.execute(
        "SELECT e.id AS event_id, d.detail_json FROM proposal_lifecycle_event e "
        "JOIN handoff_proposal_event_detail d ON d.event_id = e.id "
        "WHERE e.event_type = 'VERIFICATION' ORDER BY e.id"
    ).fetchall()
    found: list[tuple[int, dict]] = []
    for row in rows:
        detail = json.loads(row["detail_json"])
        if detail.get("phase") == "OBSERVATION" and isinstance(detail.get("batch"), dict):
            found.append((int(row["event_id"]), detail))
    return found


def _patch_observation_batch(h: _Harness, cycle_id: str, mutate) -> None:
    matched = [
        (event_id, detail)
        for event_id, detail in _observation_details(h)
        if detail.get("cycle_id") == cycle_id
    ]
    assert matched, f"no observation batch for {cycle_id}"
    event_id, detail = matched[-1]
    mutate(detail)
    h.conn.execute(
        "UPDATE handoff_proposal_event_detail SET detail_json = ? WHERE event_id = ?",
        (json.dumps(detail, ensure_ascii=False), event_id),
    )
    h.conn.commit()


def _replace_ref_param(ref: str, key: str, value: str) -> str:
    updated, count = re.subn(
        rf"([?&]{re.escape(key)}=)[^&]*", lambda match: match.group(1) + value, ref, count=1,
    )
    assert count == 1, f"missing {key} in {ref}"
    return updated


def _for_each_metric_ref(detail: dict, transform) -> None:
    for metric in detail["batch"]["metrics"]:
        metric["result_ref"] = transform(metric["result_ref"], metric)


def _assert_closeout_rejected(h: _Harness, *fragments: str) -> str:
    """关单必须被 2041/409 拒绝，且 event/ack/archive/loop 原证据完全不变。"""
    before_event = _event_state(h)
    before_ack = _ack_state(h)
    with pytest.raises(ApiError) as caught:
        h.service.ack_event(EVENT_CODE, {"action": "close", "note": "must not stick"}, _meta())
    assert caught.value.code == 2041 and caught.value.http_status == 409
    for fragment in fragments:
        assert fragment in caught.value.message, caught.value.message
    assert _event_state(h) == before_event
    assert _ack_state(h) == before_ack
    return caught.value.message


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
        assert archive["summary"]["closed"] == 1
        assert archive["summary"]["falsified"] == 0
        assert archive["summary"]["falsified_archives"] == 0
        assert archive["summary"]["gain_archives"] == 0
        assert archive["summary"]["rolled_back_gain_archives"] == 1
        assert archive["summary"]["archive_total"] == 1
        assert archive["summary"]["cumulative_gain_pp"] == 0
        records = archive["verification_records"]
        assert len(records) == 1
        assert records[0]["status"] == "CONFIRMED"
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
        assert records[0]["is_rolled_back"] is False
        assert records[0]["rollback_status"] == "NOT_REQUIRED"

        with pytest.raises(ApiError) as caught:
            h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert caught.value.code == 2041 and caught.value.http_status == 409
        assert "falsified" in caught.value.message
        row = h.conn.execute(
            "SELECT status, closed_at FROM event WHERE id = ?", (h.event_id,),
        ).fetchone()
        assert tuple(row) == ("analyzing", None)


# -- P0-3: closeout may only bind a verifiable RUN of this proposal/cycle/batch --


def test_ack_rejects_unmapped_batches_with_unrelated_completed_run_backfill(
    tmp_path, monkeypatch,
):
    """Codex P0-3 unmapped mode: a completed same-adapter RUN in event backfill
    must never close when the confirmed observation batches map to no RUN."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        h.conn.execute("UPDATE run SET run_code = 'other-' || id WHERE run_code LIKE 'RETEST-GAIN-%'")
        unrelated = h.insert_run("UNRELATED-OTHER")
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (unrelated, h.event_id),
        )
        h.conn.commit()
        unrelated_row = h.conn.execute(
            "SELECT run_code, adapter_id, status FROM run WHERE id = ?", (unrelated,),
        ).fetchone()
        assert tuple(unrelated_row) == ("UNRELATED-OTHER", 1, "completed")
        assert unrelated != h.original_run_id

        _assert_closeout_rejected(
            h, "未映射", "无权威", "batch_id: RETEST-GAIN-cycle-1",
        )
        assert _event_state(h) == ("analyzing", unrelated, None)
        assert h.conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 1
        ack_rows = h.conn.execute("SELECT COUNT(*) FROM management_event_ack").fetchone()[0]
        assert ack_rows == 0


def test_ack_rejects_unmapped_batches_without_any_backfill(tmp_path, monkeypatch):
    """No backfill must not be guessed as any completed same-adapter RUN."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        h.conn.execute("UPDATE run SET run_code = 'other-' || id WHERE run_code LIKE 'RETEST-GAIN-%'")
        unrelated = h.insert_run("UNRELATED-OTHER")
        h.conn.commit()
        assert _event_state(h) == ("analyzing", None, None)
        _assert_closeout_rejected(h, "未映射", "无权威")
        assert _event_state(h) == ("analyzing", None, None)
        assert unrelated != h.original_run_id
        assert h.conn.execute("SELECT COUNT(*) FROM management_event_ack").fetchone()[0] == 0


def test_ack_rejects_explicit_mismatched_backfill(tmp_path, monkeypatch):
    """Codex P0-3 mismatched mode: existing verification_run_id != final-cycle RUN."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        unrelated = h.insert_run("UNRELATED-OTHER")
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (unrelated, h.event_id),
        )
        h.conn.commit()
        _assert_closeout_rejected(h, "不一致", "最终观察周期", "已有：", "应为：")
        assert _event_state(h) == ("analyzing", unrelated, None)
        assert expected != unrelated


def test_ack_rejects_backfill_pointing_to_earlier_cycle_run(tmp_path, monkeypatch):
    """Even a genuinely bound RUN of cycle-1 is the wrong cycle for closeout;
    the event must bind the final locked observation cycle's verification RUN."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        earlier = _run_id_by_code(h, "RETEST-GAIN-cycle-1")
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (earlier, h.event_id),
        )
        h.conn.commit()
        _assert_closeout_rejected(h, "不一致", "最终观察周期")
        assert _event_state(h) == ("analyzing", earlier, None)
        assert earlier != expected


def test_ack_rejects_two_candidate_runs_for_one_batch(tmp_path, monkeypatch):
    """batch_id names one valid RUN while result_ref.run names another valid RUN:
    two candidates for one observation batch must be rejected as ambiguous."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        batch_bound = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        unrelated = h.insert_run("UNRELATED-OTHER")
        assert unrelated != batch_bound

        def _retarget(detail: dict) -> None:
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(ref, "run", "UNRELATED-OTHER"),
            )

        _patch_observation_batch(h, "cycle-2", _retarget)
        _assert_closeout_rejected(h, "多候选", "错配", "不同候选 RUN")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_metric_refs_pointing_to_two_runs(tmp_path, monkeypatch):
    """A single observation batch whose own metric locators name two RUNs is ambiguous."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        h.insert_run("UNRELATED-OTHER")

        def _append_conflicting_metric(detail: dict) -> None:
            metrics = detail["batch"]["metrics"]
            extra = dict(metrics[0])
            extra["metric_id"] = "recall_cross_domain"
            ref = extra["result_ref"].replace("recall_in_domain", "recall_cross_domain")
            extra["result_ref"] = _replace_ref_param(ref, "run", "UNRELATED-OTHER")
            metrics.append(extra)

        _patch_observation_batch(h, "cycle-2", _append_conflicting_metric)
        _assert_closeout_rejected(h, "多个 RUN", "多候选")
        assert _event_state(h) == ("analyzing", None, None)


@pytest.mark.parametrize(
    ("case", "mutate", "fragments"),
    [
        (
            "batch-path",
            lambda ref, _metric: ref.replace(
                "report-store://RETEST-GAIN-cycle-2/", "report-store://RETEST-GAIN-OTHER/",
            ),
            ("批次", "不一致"),
        ),
        (
            "task",
            lambda ref, _metric: _replace_ref_param(ref, "task", "TASK-OTHER"),
            ("task", "不一致"),
        ),
        (
            "metric",
            lambda ref, _metric: ref.replace("/recall_in_domain?", "/other_metric?"),
            ("指标", "不一致"),
        ),
        (
            "missing-run",
            lambda ref, _metric: re.sub(r"(?<=[?&])run=[^&]*&?", "", ref),
            ("run 参数",),
        ),
        (
            "duplicate-run",
            lambda ref, _metric: ref + "&run=UNRELATED-OTHER",
            ("run 参数",),
        ),
    ],
)
def test_ack_rejects_locator_inconsistent_with_batch_or_task(
    tmp_path, monkeypatch, case, mutate, fragments,
):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)

        def _mutate(detail: dict) -> None:
            _for_each_metric_ref(detail, mutate)

        _patch_observation_batch(h, "cycle-2", _mutate)
        _assert_closeout_rejected(h, *fragments)
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_cycle_two_locator_pointing_to_cycle_one_run(tmp_path, monkeypatch):
    """Wrong-cycle mapping: cycle-2 batch locator names cycle-1's RUN."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)

        def _retarget(detail: dict) -> None:
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(ref, "run", "RETEST-GAIN-cycle-1"),
            )

        _patch_observation_batch(h, "cycle-2", _retarget)
        _assert_closeout_rejected(h, "多候选", "错配", "不同候选 RUN")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_reused_batch_identity_across_cycles(tmp_path, monkeypatch):
    """Two locked observation cycles must not share one batch/task identity."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)

        def _reuse_cycle_one(detail: dict) -> None:
            batch = detail["batch"]
            batch["batch_id"] = "RETEST-GAIN-cycle-1"
            batch["task_id"] = "TASK-cycle-1"
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: ref.replace(
                    "report-store://RETEST-GAIN-cycle-2/", "report-store://RETEST-GAIN-cycle-1/",
                ),
            )
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(
                    _replace_ref_param(ref, "run", "RETEST-GAIN-cycle-1"), "task", "TASK-cycle-1",
                ),
            )

        _patch_observation_batch(h, "cycle-2", _reuse_cycle_one)
        _assert_closeout_rejected(h, "复用了同一复测批次")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_bare_batch_id_run_without_authoritative_mapping(tmp_path, monkeypatch):
    """run_code == batch_id alone is not an authoritative batch->RUN association.

    Locator run params are report-store RUN ids that match no management RUN;
    the management RUNs named after the batches exist and are completed, but
    without sync-meta/projection provenance they must not be guessed."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)

        for cycle_id in ("cycle-1", "cycle-2"):
            _patch_observation_batch(
                h, cycle_id,
                lambda detail, cid=cycle_id: _for_each_metric_ref(
                    detail,
                    lambda ref, _metric: _replace_ref_param(
                        ref, "run", f"REPORT-RUN-{cid}",
                    ),
                ),
            )
        # The batch-named management RUNs exist, completed, same adapter,
        # non-original — exactly the facts that used to be (too) sufficient.
        assert _run_id_by_code(h, "RETEST-GAIN-cycle-2") != h.original_run_id
        _assert_closeout_rejected(h, "未映射", "无权威")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_accepts_direct_locator_run_even_when_batch_id_differs(tmp_path, monkeypatch):
    """Direct mapping is the result_ref ``run`` parameter; batch_id need not equal
    the management RUN code (batch_id is not guessed, but it is not required either)."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        direct = h.insert_run("VERIFY-RUN-9")

        def _retarget(detail: dict) -> None:
            batch = detail["batch"]
            batch["batch_id"] = "BATCH-EXPLICIT-2"
            batch["task_id"] = "TASK-EXPLICIT-2"
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: ref.replace(
                    "report-store://RETEST-GAIN-cycle-2/", "report-store://BATCH-EXPLICIT-2/",
                ),
            )
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(
                    _replace_ref_param(ref, "run", "VERIFY-RUN-9"), "task", "TASK-EXPLICIT-2",
                ),
            )

        _patch_observation_batch(h, "cycle-2", _retarget)
        result = h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert result.http_status == 200
        assert result.body["data"]["verification_run_id"] == direct
        state = _event_state(h)
        assert state[0] == "closed" and state[1] == direct and state[2] is not None


@pytest.mark.parametrize(
    ("case", "mutate", "fragment"),
    [
        (
            "not-completed",
            lambda h, run_id: h.conn.execute(
                "UPDATE run SET status = 'failed' WHERE id = ?", (run_id,),
            ),
            "尚未完成",
        ),
        (
            "soft-deleted",
            lambda h, run_id: h.conn.execute(
                "INSERT INTO management_run_meta(run_id, created_ts, deleted_at) "
                "VALUES (?, 0, '2026-12-21T00:00:00+00:00')",
                (run_id,),
            ),
            "已软删除",
        ),
    ],
)
def test_ack_rejects_mapped_run_that_is_not_completed_or_is_soft_deleted(
    tmp_path, monkeypatch, case, mutate, fragment,
):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        run2 = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        mutate(h, run2)
        h.conn.commit()
        _assert_closeout_rejected(h, fragment)
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_locator_pointing_to_original_incident_run(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)

        def _retarget(detail: dict) -> None:
            _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(ref, "run", "RUN-ALIGN-BASE"),
            )

        _patch_observation_batch(h, "cycle-2", _retarget)
        _assert_closeout_rejected(h, "原故障 RUN")
        assert _event_state(h) == ("analyzing", None, None)


def _retarget_locator_runs_to_report_store_ids(h: _Harness) -> None:
    for cycle_id in ("cycle-1", "cycle-2"):
        _patch_observation_batch(
            h, cycle_id,
            lambda detail, cid=cycle_id: _for_each_metric_ref(
                detail,
                lambda ref, _metric: _replace_ref_param(ref, "run", f"REPORT-RUN-{cid}"),
            ),
        )


def _claim_sync_meta(h: _Harness, run_id: int, batch_id: str) -> None:
    h.conn.execute(
        "INSERT INTO management_run_meta(run_id, created_ts, request_id, idempotency_key) "
        "VALUES (?, ?, ?, NULL)",
        (run_id, h.base.timestamp(), f"sync-report-store:{batch_id}"),
    )
    h.conn.commit()


def test_ack_binds_via_sync_meta_when_locator_run_is_report_store_run_id(tmp_path, monkeypatch):
    """Equivalent mapping ①: management_run_meta.request_id ties the batch 1:1."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        _retarget_locator_runs_to_report_store_ids(h)
        for cycle_id in ("cycle-1", "cycle-2"):
            run_id = _run_id_by_code(h, f"RETEST-GAIN-{cycle_id}")
            _claim_sync_meta(h, run_id, f"RETEST-GAIN-{cycle_id}")
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")

        result = h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert result.http_status == 200
        assert result.body["data"]["status"] == "closed"
        assert result.body["data"]["verification_run_id"] == expected
        state = _event_state(h)
        assert state[0] == "closed" and state[1] == expected and state[2] is not None
        loop = h.conn.execute(
            "SELECT stage_status FROM evolution_loop WHERE id = ?", (h.loop_id,),
        ).fetchone()
        assert loop["stage_status"] == "done"


def test_ack_binds_via_report_store_projection_caliber_when_locator_run_is_report_store_id(
    tmp_path, monkeypatch,
):
    """Equivalent mapping ②: agent_shared_input projection caliber + run_code==batch_id."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        _retarget_locator_runs_to_report_store_ids(h)
        for cycle_id in ("cycle-1", "cycle-2"):
            run_id = _run_id_by_code(h, f"RETEST-GAIN-{cycle_id}")
            h.conn.execute(
                "INSERT INTO run_metric(run_id, metric_code, value, value_unit, sample_size, "
                "status_light, caliber_json, computed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    run_id, METRIC, 0.88, "ratio", 252, "green",
                    json.dumps({
                        "schema": "openkb-eval->agent-shared-v1.3",
                        "task_id": TARGET_ID,
                    }),
                    h.base.isoformat(),
                ),
            )
        h.conn.commit()
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")

        result = h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert result.http_status == 200
        assert result.body["data"]["verification_run_id"] == expected
        assert _event_state(h)[0] == "closed"


def test_ack_rejects_batch_code_run_with_non_projection_metric_rows(tmp_path, monkeypatch):
    """Equivalent mapping ② needs the report-store projection caliber schema."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        _retarget_locator_runs_to_report_store_ids(h)
        for cycle_id in ("cycle-1", "cycle-2"):
            run_id = _run_id_by_code(h, f"RETEST-GAIN-{cycle_id}")
            h.conn.execute(
                "INSERT INTO run_metric(run_id, metric_code, value, value_unit, sample_size, "
                "status_light, caliber_json, computed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    run_id, METRIC, 0.88, "ratio", 252, "green",
                    json.dumps({"schema": "some-other-projection"}),
                    h.base.isoformat(),
                ),
            )
        h.conn.commit()
        _assert_closeout_rejected(h, "未映射", "无权威")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_sync_meta_on_run_with_different_code(tmp_path, monkeypatch):
    """request_id alone is not enough: the sync run must also be run_code == batch_id."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        _retarget_locator_runs_to_report_store_ids(h)
        run1 = _run_id_by_code(h, "RETEST-GAIN-cycle-1")
        _claim_sync_meta(h, run1, "RETEST-GAIN-cycle-1")
        unrelated = h.insert_run("UNRELATED-OTHER")
        _claim_sync_meta(h, unrelated, "RETEST-GAIN-cycle-2")

        _assert_closeout_rejected(h, "同步关联 RUN 编号与观察批次不一致")
        assert _event_state(h) == ("analyzing", None, None)


def test_ack_rejects_multiple_runs_claiming_same_sync_meta(tmp_path, monkeypatch):
    """Two LIVE runs claiming sync-report-store:<batch> is an ambiguous equivalence."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        _retarget_locator_runs_to_report_store_ids(h)
        for cycle_id in ("cycle-1", "cycle-2"):
            run_id = _run_id_by_code(h, f"RETEST-GAIN-{cycle_id}")
            _claim_sync_meta(h, run_id, f"RETEST-GAIN-{cycle_id}")
        extra = h.insert_run("UNRELATED-OTHER")
        _claim_sync_meta(h, extra, "RETEST-GAIN-cycle-2")

        _assert_closeout_rejected(h, "多个候选 RUN", "多候选")
        assert _event_state(h) == ("analyzing", None, None)


@pytest.mark.parametrize("claim", ["verification_run_id", "run_id"])
def test_ack_rejects_cross_order_run_claimed_by_other_event(tmp_path, monkeypatch, claim):
    """A verification RUN already bound to another event/order must be rejected."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        target = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        ts = h.base.isoformat()
        if claim == "verification_run_id":
            h.conn.execute(
                "INSERT INTO event(event_code,metric_code,adapter_id,run_id,metric_value,"
                "target_value,breach_value,breach_desc,level,status,verification_run_id,"
                "created_at,closed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("EVT-OTHER-CLAIM", METRIC, 1, h.original_run_id, 0.80, 0.90, 0.10,
                 "other order", "T2", "closed", target, ts, ts),
            )
        else:
            h.conn.execute(
                "INSERT INTO event(event_code,metric_code,adapter_id,run_id,metric_value,"
                "target_value,breach_value,breach_desc,level,status,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("EVT-OTHER-CLAIM", METRIC, 1, target, 0.80, 0.90, 0.10,
                 "other order", "T2", "analyzing", ts),
            )
        h.conn.commit()
        _assert_closeout_rejected(h, "跨单", "已绑定其他事件")
        assert _event_state(h) == ("analyzing", None, None)


def _seed_foreign_proposal_observation(h: _Harness) -> str:
    """Queue another proposal on another event that reuses cycle-2's batch."""
    ts = h.base.isoformat()
    other_event = int(h.conn.execute(
        "INSERT INTO event(event_code,metric_code,adapter_id,run_id,metric_value,target_value,"
        "breach_value,breach_desc,level,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "RETURNING id",
        ("EVT-FOREIGN-PROP", METRIC, 1, h.original_run_id, 0.80, 0.90, 0.10,
         "foreign event", "T2", "analyzing", ts),
    ).fetchone()[0])
    other_loop = int(h.conn.execute(
        "INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,stage,stage_status,"
        "started_at) VALUES (?,?,?,?,?,?,?) RETURNING id",
        ("LOOP-FOREIGN-PROP", other_event, "T2", "foreign", 5, "waiting_approval", ts),
    ).fetchone()[0])
    other_attr = int(h.conn.execute(
        "INSERT INTO attribution_record(attribution_code,event_id,loop_id,round,status,"
        "root_cause_class,hypothesis,created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
        ("ATTR-FOREIGN-PROP", other_event, other_loop, 1, "SUFFICIENT_EVIDENCE",
         "CONFIG", "foreign drift", ts),
    ).fetchone()[0])
    base = _submission()
    foreign = base.model_copy(update={
        "run_id": "RUN-FOREIGN-BASE",
        "proposal": base.proposal.model_copy(update={
            "proposal_id": "PROP-FOREIGN", "incident_ref": "EVT-FOREIGN-PROP",
        }),
    })
    h.store.save_drafts(
        other_loop, other_attr, [foreign], evidence_codes={"EV-01": "ALIGN-r1-EV-01"},
    )
    queued = h.store.enqueue([foreign])[0].record
    h.conn.commit()
    assert queued is not None
    foreign_ref = queued.proposal_ref
    change_id = int(h.conn.execute(
        "SELECT id FROM change_request WHERE chg_code = ?", (foreign_ref,),
    ).fetchone()[0])
    batch = next(
        detail["batch"] for _, detail in _observation_details(h)
        if detail.get("cycle_id") == "cycle-2"
    )
    detail = {
        "batch": batch, "cycle_id": "cycle-2", "issues": [],
        "phase": "OBSERVATION", "request_id": "retest:foreign",
    }
    event_code = "proposal-event:foreign-observation"
    cursor = h.conn.execute(
        "INSERT INTO proposal_lifecycle_event(event_code,proposal_id,event_type,actor,"
        "occurred_at,prior_status,resulting_status,detail_ref,result_ref) "
        "VALUES (?,?,?,?,?,?,?,?,NULL)",
        (event_code, change_id, "VERIFICATION", "reviewer_a", ts, "VERIFYING", "VERIFYING",
         f"handoff-proposal-event:{event_code}"),
    )
    h.conn.execute(
        "INSERT INTO handoff_proposal_event_detail(event_id,detail_json) VALUES (?,?)",
        (int(cursor.lastrowid), json.dumps(detail, ensure_ascii=False)),
    )
    h.conn.commit()
    return foreign_ref


def test_ack_rejects_cross_proposal_observation_batch_reuse(tmp_path, monkeypatch):
    """Another proposal's observation cycle citing this batch/RUN must be rejected."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        foreign_ref = _seed_foreign_proposal_observation(h)
        assert foreign_ref != h.ref
        _assert_closeout_rejected(h, "跨提案")
        assert _event_state(h) == ("analyzing", None, None)


def test_duplicate_closeout_is_idempotent_and_keeps_original_binding(tmp_path, monkeypatch):
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        first = h.service.ack_event(
            EVENT_CODE, {"action": "close", "note": "first close"}, _meta(),
        )
        assert first.http_status == 200 and first.body["data"]["verification_run_id"] == expected
        state_after_first = _event_state(h)
        ack_after_first = _ack_state(h)
        assert state_after_first[0] == "closed" and state_after_first[1] == expected

        # A later completed RUN must never steal the binding on replay.
        h.insert_run("RETEST-GAIN-LATE")
        second = h.service.ack_event(
            EVENT_CODE, {"action": "close", "note": "replay must not overwrite"}, _meta(),
        )
        assert second.http_status == 200
        assert second.body["data"]["status"] == "closed"
        assert second.body["data"]["verification_run_id"] == expected
        assert _event_state(h) == state_after_first
        assert _ack_state(h) == ack_after_first
        assert h.conn.execute(
            "SELECT status FROM run WHERE id = ?", (expected,),
        ).fetchone()[0] == "completed"


def test_closed_formal_replay_rejected_when_binding_evidence_no_longer_valid(
    tmp_path, monkeypatch,
):
    """Replaying closeout on a closed formal event still re-validates the binding;
    tampered/removed evidence is rejected without mutating the closed event."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        closed_at = _event_state(h)[2]
        unrelated = h.insert_run("UNRELATED-OTHER")
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (unrelated, h.event_id),
        )
        h.conn.commit()
        _assert_closeout_rejected(h, "重放拒绝", "不一致")
        assert _event_state(h) == ("closed", unrelated, closed_at)

        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (expected, h.event_id),
        )
        h.conn.execute("DELETE FROM evolution_archive")
        h.conn.commit()
        _assert_closeout_rejected(h, "evolution_archive")
        assert _event_state(h) == ("closed", expected, closed_at)


def test_ack_closeout_commit_is_visible_to_another_connection(tmp_path, monkeypatch):
    """The closeout binding, ack row and loop transition must be committed."""
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        expected = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        result = h.service.ack_event(
            EVENT_CODE, {"action": "close", "note": "commit-visibility"}, _meta(),
        )
        assert result.http_status == 200
        other = sqlite3.connect(h.service.database)
        try:
            event_row = other.execute(
                "SELECT status, verification_run_id, closed_at FROM event WHERE id = ?",
                (h.event_id,),
            ).fetchone()
            ack_row = other.execute(
                "SELECT note, acked_at, actor FROM management_event_ack WHERE event_id = ?",
                (h.event_id,),
            ).fetchone()
            loop_row = other.execute(
                "SELECT stage_status FROM evolution_loop WHERE id = ?", (h.loop_id,),
            ).fetchone()
        finally:
            other.close()
        assert event_row[0] == "closed" and event_row[1] == expected
        assert event_row[2] is not None
        assert ack_row is not None and ack_row[0] == "commit-visibility"
        assert ack_row[1] is not None and ack_row[2] is not None
        assert loop_row[0] == "done"


def test_revoke_clears_stale_backfill_even_before_close(tmp_path, monkeypatch):
    """Revoke must clear a stale host-backfilled verification_run_id even if the
    event was never closed (e.g. a previously rejected mismatched close)."""
    meta = RequestMeta(user="reviewer_a", role="operator")
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        unrelated = h.insert_run("UNRELATED-OTHER")
        h.conn.execute(
            "UPDATE event SET verification_run_id = ? WHERE id = ?", (unrelated, h.event_id),
        )
        h.conn.commit()
        revoked = h.service.revoke_change_request(
            h.ref, {"reason": "rollback with stale backfill"}, meta,
        ).body["data"]
        assert revoked["status"] == "SUCCEEDED"
        assert _event_state(h) == ("analyzing", None, None)


def test_revoked_gain_then_new_confirmed_proposal_closes_with_new_cycle_run(
    tmp_path, monkeypatch,
):
    """After revoke, the rolled-back gain stays in archive as rolled back, and a
    new confirmed proposal on the same event binds only its own new cycles/RUNs."""
    meta = RequestMeta(user="reviewer_a", role="operator")
    with _harness(tmp_path, monkeypatch) as h:
        _confirm_gain(h)
        first_run = _run_id_by_code(h, "RETEST-GAIN-cycle-2")
        first_close = h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert first_close.body["data"]["verification_run_id"] == first_run

        revoked = h.service.revoke_change_request(
            h.ref, {"reason": "post-closeout rollback"}, meta,
        ).body["data"]
        assert revoked["status"] == "SUCCEEDED"
        assert _event_state(h) == ("analyzing", None, None)
        old_ref = h.ref

        # New real observation cycles for a new proposal on the same event but a
        # new evolution loop (v1.2 allows one formal archive per loop/cycle):
        # distinct batch/RUN ids, so the old rolled-back archive cannot be reused.
        h.base = h.base + timedelta(minutes=10)
        h.provider.prefix = "RETEST-GAIN-R2"
        second_loop = int(h.conn.execute(
            "INSERT INTO evolution_loop(loop_code,event_id,level,trigger_desc,stage,"
            "stage_status,started_at) VALUES (?,?,?,?,?,?,?) RETURNING id",
            ("LOOP-ALIGN-2", h.event_id, "T2", "closeout alignment round 2", 5,
             "waiting_approval", h.base.isoformat()),
        ).fetchone()[0])
        second_attr = int(h.conn.execute(
            "INSERT INTO attribution_record(attribution_code,event_id,loop_id,round,status,"
            "root_cause_class,hypothesis,created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING id",
            ("ATTR-ALIGN-2", h.event_id, second_loop, 1, "SUFFICIENT_EVIDENCE",
             "CONFIG", "retrieval configuration drift r2", h.base.isoformat()),
        ).fetchone()[0])
        base = _submission()
        second = base.model_copy(update={
            "run_id": "RUN-ALIGN-BASE-2",
            "proposal": base.proposal.model_copy(update={
                "proposal_id": "PROP-ALIGN-2", "incident_ref": EVENT_CODE,
            }),
        })
        h.store.save_drafts(
            second_loop, second_attr, [second],
            evidence_codes={"EV-01": "ALIGN-r1-EV-01"},
        )
        queued = h.store.enqueue([second])[0].record
        assert queued is not None and queued.proposal_ref != old_ref
        h.conn.commit()
        h.loop_id = second_loop
        h.attribution_id = second_attr
        h.ref = queued.proposal_ref
        _confirm_gain(h, expected_archives=2)

        rows = h.conn.execute(
            "SELECT verdict, rollback_at FROM evolution_archive ORDER BY id"
        ).fetchall()
        assert [(row["verdict"], row["rollback_at"] is None) for row in rows] == [
            ("gain_confirmed", False), ("gain_confirmed", True),
        ]
        expected = _run_id_by_code(h, "RETEST-GAIN-R2-cycle-2")
        assert expected != first_run

        result = h.service.ack_event(EVENT_CODE, {"action": "close"}, _meta())
        assert result.http_status == 200
        assert result.body["data"]["verification_run_id"] == expected
        state = _event_state(h)
        assert state[0] == "closed" and state[1] == expected and state[2] is not None

        archive = h.service.evolution_archive({}, meta).body["data"]
        assert archive["summary"]["closed"] == 2
        assert archive["summary"]["gain_archives"] == 1
        assert archive["summary"]["rolled_back_gain_archives"] == 1
        assert archive["summary"]["falsified_archives"] == 0
        assert archive["summary"]["archive_total"] == 2
        assert [item["is_gain_confirmation"] for item in archive["items"]] == [True, False]
        assert archive["items"][1]["is_rolled_back"] is True
        assert archive["items"][1]["proposal_id"] != archive["items"][0]["proposal_id"]
