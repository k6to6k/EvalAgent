"""B-side formal management merge contract on isolated SQLite and target JSON.

Exercises the real ``FormalManagementService`` path: a main-database formal
handoff proposal (high-risk ``retrieval_config`` ``retrieve_top_k`` 5 -> 20),
two distinct-role approvers, capability-gated signatures, real JSON writes and
rollback, restart idempotency, effective-risk signature thresholds and the
anti-forgery fields of ``get_change_request``.  No network/external service.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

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
    EvidenceRef,
    EvidenceSource,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    RollbackStatus,
)
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.change_executor_router import build_change_executor_router  # noqa: E402
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore  # noqa: E402
from openkb_eval.evolve.management.common import ApiError, RequestMeta  # noqa: E402
from openkb_eval.evolve.proposal_store import (  # noqa: E402
    ProposalPersistenceError,
    ProposalSubmission,
)
from openkb_eval.evolve.risk_policy import evaluate  # noqa: E402

TARGET_ID = "wiki_zh"
INITIAL_STATE = {
    "multi_hop_mode": "single_shot",
    "per_doc_dedup": False,
    "query_decomposition": False,
    "rerank_enabled": False,
    "retrieve_top_k": 5,
}
ROSTER = ApprovalRoster(approvers=(
    Approver("reviewer_a", "quality"),
    Approver("reviewer_b", "operations"),
))
# Includes the proposer ("EvalAgent") on purpose: even a roster member must not self-approve.
SELF_ROSTER = ApprovalRoster(approvers=(
    Approver("reviewer_a", "quality"),
    Approver("reviewer_b", "operations"),
    Approver("EvalAgent", "automation"),
))


def _submission(
    proposal_id: str = "PROP-FORMAL-HIGH",
    *,
    risk: RiskLevel = RiskLevel.HIGH,
    after: int = 20,
    target_id: str = TARGET_ID,
    target_component: str | None = None,
    before_top_k: int = 5,
    proposal_type: ProposalType = ProposalType.RETRIEVAL_CONFIG,
) -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-FORMAL",
        round=1,
        target_id=target_id,
        recipe_id="RCP-FORMAL",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id=proposal_id,
            incident_ref="INC-FORMAL",
            attribution_ref="ATTR-FORMAL",
            proposal_type=proposal_type,
            target_component=target_component or (
                f"{target_id}.retrieval"
                if proposal_type is ProposalType.RETRIEVAL_CONFIG
                else f"{target_id}.{proposal_type.value}"
            ),
            change_content=ChangeContent(
                before={"retrieve_top_k": before_top_k},
                after={"retrieve_top_k": after},
            ),
            rationale="formal merge contract: retrieve_top_k change",
            evidence_chain=["EV-01"],
            expected_gain="controlled retrieval parameter change",
            rollback_plan="restore the previous retrieval configuration",
            risk_level=risk,
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-01",
                source=EvidenceSource.METRIC_RESULT,
                locator="report-store://formal-merge-contract",
                supports="isolated formal contract fixture",
                produced_by_step=1,
                is_mock=False,
            ),
        ),
    )


def _target(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "wiki_retrieval_config.json"
    path.write_text(json.dumps(INITIAL_STATE, ensure_ascii=False), encoding="utf-8")
    return path


def _open(
    root: Path,
    target: Path,
    *,
    roster: ApprovalRoster = ROSTER,
    target_id: str = TARGET_ID,
    retrieval: bool = True,
) -> tuple[FormalManagementService, object]:
    root.mkdir(parents=True, exist_ok=True)
    if retrieval:
        router = build_change_executor_router(
            target_id=target_id, retrieval_config_path=target,
        )
    else:
        router = build_change_executor_router(target_id=target_id)
    service = FormalManagementService(
        root / "formal.sqlite", roster=roster, router=router,
        evidence_dir=root / "evidence",
    )
    return service, router


def _seed(
    service: FormalManagementService, evidence_dir: Path,
    submissions: list[ProposalSubmission],
) -> list[str]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    conn = service.connection
    with conn:
        conn.execute(
            "INSERT INTO event(event_code, metric_code, metric_value, target_value, "
            "breach_value, breach_desc, level, created_at) VALUES "
            "('EVENT-FC', 'recall_in_domain', 0.8, 0.9, 0.1, 'contract', 'T2', '2026-12-21')",
        )
        event_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO evolution_loop(loop_code, event_id, level, trigger_desc, started_at) "
            "VALUES ('LOOP-FC', ?, 'T2', 'contract', '2026-12-21')", (event_id,),
        )
        loop_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO attribution_record(attribution_code, event_id, loop_id, status, "
            "root_cause_class, hypothesis, created_at) VALUES "
            "('ATTR-FC', ?, ?, 'SUFFICIENT_EVIDENCE', 'CONFIG', 'contract', '2026-12-21')",
            (event_id, loop_id),
        )
        attribution_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO evidence(evidence_code, evidence_type, title, detail, created_at) "
            "VALUES ('FORMAL-r1-EV-01', 'metric', 'contract', 'contract', '2026-12-21')",
        )
    store = FormalProposalStore(conn, payload_root=evidence_dir)
    store.save_drafts(
        loop_id, attribution_id, submissions,
        evidence_codes={"EV-01": "FORMAL-r1-EV-01"},
    )
    results = store.enqueue(submissions)
    assert all(result.record is not None for result in results)
    conn.commit()
    return [result.record.proposal_ref for result in results if result.record is not None]


def _meta(user: str | None, *, role: str = "operator") -> RequestMeta:
    return RequestMeta(user=user, role=role)


def _target_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _journal(target: Path) -> list[tuple]:
    db = Path(str(target) + ".operations.sqlite3")
    if not db.is_file():
        return []
    with closing(sqlite3.connect(db)) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT kind, request, json_extract(receipt, '$.status') "
            "FROM operation ORDER BY rowid",
        )]


def _db(service: FormalManagementService, ref: str) -> dict:
    conn = service.connection
    request_row = tuple(conn.execute(
        "SELECT status, current_approvals, required_approvals, rollback_status "
        "FROM change_request WHERE chg_code = ?", (ref,),
    ).fetchone())
    approvals = [tuple(row) for row in conn.execute(
        "SELECT a.approver, a.approval_role, a.decision, a.note FROM change_approval a "
        "JOIN change_request r ON r.id = a.change_request_id "
        "WHERE r.chg_code = ? ORDER BY a.id", (ref,),
    )]
    events = [tuple(row) for row in conn.execute(
        "SELECT e.event_type, e.actor, e.prior_status, e.resulting_status, "
        "e.event_code, e.occurred_at "
        "FROM proposal_lifecycle_event e JOIN change_request r ON r.id = e.proposal_id "
        "WHERE r.chg_code = ? ORDER BY e.id", (ref,),
    )]
    floor_history = [tuple(row) for row in conn.execute(
        "SELECT history_id, approval_event_ref, request_id, actor, reason_code, "
        "old_snapshot_present, old_effective, old_required_signatures, old_required_approvals, "
        "old_policy_version, new_effective, new_required_signatures, new_required_approvals, "
        "new_policy_version, occurred_at "
        "FROM handoff_proposal_approval_floor_history WHERE proposal_ref = ? "
        "ORDER BY history_id", (ref,),
    )]
    archive_count = int(conn.execute(
        "SELECT COUNT(*) FROM evolution_archive a "
        "JOIN change_request r ON r.id = a.proposal_id WHERE r.chg_code = ?", (ref,),
    ).fetchone()[0])
    return {
        "request": request_row,
        "approvals": approvals,
        "events": events,
        "floor_history": floor_history,
        "archive_count": archive_count,
    }


_FLOOR_HISTORY_RAW_COLUMNS = (
    "history_id", "proposal_ref", "approval_event_ref", "request_id", "actor",
    "reason_code", "reason", "old_snapshot_present", "old_snapshot_source",
    "old_snapshot_json", "old_snapshot_sha256",
    "old_declared", "old_classified", "old_effective", "old_matched_rule",
    "old_policy_version", "old_required_signatures", "old_required_approvals",
    "new_snapshot_json", "new_snapshot_sha256",
    "new_declared", "new_classified", "new_effective", "new_matched_rule",
    "new_policy_version", "new_required_signatures", "new_required_approvals",
    "occurred_at",
)


def _floor_history_raw(service: FormalManagementService, ref: str) -> list[dict]:
    """直接读审计表原文（不经过 store 解析），用于核验原快照与摘要。"""
    rows = service.connection.execute(
        f"SELECT {', '.join(_FLOOR_HISTORY_RAW_COLUMNS)} "
        "FROM handoff_proposal_approval_floor_history WHERE proposal_ref = ? "
        "ORDER BY history_id", (ref,),
    ).fetchall()
    return [dict(zip(_FLOOR_HISTORY_RAW_COLUMNS, tuple(row), strict=True)) for row in rows]


def _floor_history(service: FormalManagementService, ref: str) -> list[dict]:
    """经 store 校验后的审计历史（含原/新快照与事件依据）。"""
    return list(service._formal_store.get_approval_floor_history(ref))


def _snapshot(service: FormalManagementService, ref: str) -> dict | None:
    row = service.connection.execute(
        "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref = ?", (ref,),
    ).fetchone()
    return json.loads(row[0]) if row is not None else None


def _raw_snapshot(service: FormalManagementService, ref: str) -> str | None:
    row = service.connection.execute(
        "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref = ?", (ref,),
    ).fetchone()
    return str(row[0]) if row is not None else None


def _implementation_payloads(service: FormalManagementService, ref: str) -> list[dict]:
    rows = service.connection.execute(
        "SELECT d.detail_json FROM proposal_lifecycle_event e "
        "JOIN handoff_proposal_event_detail d ON d.event_id = e.id "
        "JOIN change_request r ON r.id = e.proposal_id "
        "WHERE r.chg_code = ? AND e.event_type = 'IMPLEMENTATION' ORDER BY e.id",
        (ref,),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _instrument(router: object) -> list[dict]:
    executor = router._executors["retrieval"]
    original = executor.write_state
    writes: list[dict] = []

    def counted(state: dict) -> None:
        writes.append(dict(state))
        original(state)

    executor.write_state = counted
    return writes


def _flaky(router: object) -> dict:
    executor = router._executors["retrieval"]
    original = executor.write_state
    state = {"fail": True, "writes": []}

    def write(value: dict) -> None:
        if state["fail"]:
            raise OSError("simulated target write failure")
        state["writes"].append(dict(value))
        original(value)

    executor.write_state = write
    return state


def test_formal_retrieval_two_role_approval_applies_once_with_receipt_history(tmp_path: Path) -> None:
    root = tmp_path / "apply"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission()])[0]
        initial = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert initial["status"] == "pending"
        assert initial["risk_level"] == "high"
        assert (initial["current_approvals"], initial["required_approvals"]) == (0, 2)
        assert initial["allowed_actions"] == ["approve", "reject"]
        capability = initial["execution_capability"]
        assert capability["supported"] is True and capability["codes"] == []
        assert capability["change_component"] == "retrieval"
        assert initial["signing_preflight"]["supported"] is True
        assert initial["implementation_result"]["status"] == "NOT_IMPLEMENTED"
        assert initial["implementation_result"]["receipts"] == []
        assert initial["signed_by_viewer"] is False
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        first = service.approve_change_request(
            ref, {"note": "reviewer_a approves"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert (first["current_approvals"], first["required_approvals"]) == (1, 2)
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        db = _db(service, ref)
        assert db["request"] == ("partially_approved", 1, 2, "NOT_REQUIRED")
        assert db["approvals"] == [("reviewer_a", "first", "approved", "reviewer_a approves")]
        assert [event[0] for event in db["events"]] == ["APPROVAL"]

        partial = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert partial["signed_by_viewer"] is True
        # Signed actors have no further valid decision: the lifecycle forbids
        # changing an existing approval, so the API must not advertise reject.
        assert partial["allowed_actions"] == []
        assert partial["viewer"]["can_sign"] is False
        assert partial["implementation_result"]["status"] == "NOT_IMPLEMENTED"
        assert partial["implementation_result"]["receipts"] == []
        reviewer_b_view = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert "approve" in reviewer_b_view["allowed_actions"]

        second = service.approve_change_request(
            ref, {"note": "reviewer_b co-signs"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert (second["current_approvals"], second["required_approvals"]) == (2, 2)
        expected = {**INITIAL_STATE, "retrieve_top_k": 20}
        assert _target_state(target) == expected
        assert writes == [expected]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]

        db = _db(service, ref)
        assert db["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
        assert db["approvals"] == [
            ("reviewer_a", "first", "approved", "reviewer_a approves"),
            ("reviewer_b", "second", "approved", "reviewer_b co-signs"),
        ]
        assert [(event[0], event[2], event[3]) for event in db["events"]] == [
            ("APPROVAL", "pending", "partially_approved"),
            ("APPROVAL", "partially_approved", "approved"),
            ("IMPLEMENTATION", "approved", "approved"),
            ("IMPLEMENTATION", "approved", "APPLIED"),
        ]
        record = service._formal_store.get(ref)
        assert record is not None and record.status is ProposalStatus.APPLIED
        assert record.rollback_status is RollbackStatus.NOT_REQUIRED
        payloads = _implementation_payloads(service, ref)
        assert [payload["status"] for payload in payloads] == ["WAITING", "APPLIED"]
        receipt = payloads[-1]["receipt"]
        assert receipt["status"] == "APPLIED" and receipt["proposal_ref"] == ref
        assert receipt["request_id"] == f"auto-apply:{ref}"
        assert receipt["before_version"] != receipt["after_version"]
        assert receipt["effective_at"]

        detail = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert detail["status"] == "APPLIED"
        assert detail["rollback_status"] == "NOT_REQUIRED"
        assert detail["execution_capability"]["supported"] is True
        assert detail["allowed_actions"] == ["revoke"]
        impl = detail["implementation_result"]
        assert impl["status"] == "APPLIED" and len(impl["receipts"]) == 1
        assert impl["receipts"][0]["receipt_ref"] == receipt["receipt_ref"]
        assert impl["receipts"][0]["receipt_status"] == "APPLIED"
        assert "不等于 APPLIED" in impl["warning"]
        assert [item["user"] for item in detail["approvals"]] == ["reviewer_a", "reviewer_b"]
        assert [item["role"] for item in detail["approvals"]] == ["first", "second"]
        timeline = detail["timeline"]
        assert [item["event_type"] for item in timeline] == [
            "APPROVAL", "APPROVAL", "IMPLEMENTATION", "IMPLEMENTATION",
        ]
        impl_events = [item for item in timeline if item["event_type"] == "IMPLEMENTATION"]
        assert [item["outcome"] for item in impl_events] == ["WAITING", "APPLIED"]
        assert impl_events[-1]["receipt_ref"] == receipt["receipt_ref"]
        assert sum(1 for item in impl_events if item["receipt_ref"]) == 1
    finally:
        service.close()


def test_duplicate_and_out_of_order_signatures_never_advance_or_write(tmp_path: Path) -> None:
    root = tmp_path / "duplicate"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-DUP")])[0]
        with pytest.raises(ApiError) as exc:
            service.approve_change_request(
                ref, {"note": "wrong first slot", "approver_role": "second"},
                _meta("reviewer_a"),
            )
        assert (exc.value.code, exc.value.http_status) == (1042, 409)
        assert _db(service, ref)["approvals"] == []
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        first = service.approve_change_request(
            ref, {"note": "first approval"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        before = _db(service, ref)

        # Different decision/reason from the same signer is rejected.
        with pytest.raises(ApiError) as exc:
            service.approve_change_request(
                ref, {"note": "changed mind"}, _meta("reviewer_a"),
            )
        assert (exc.value.code, exc.value.http_status) == (1042, 409)
        assert _db(service, ref) == before
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        # Same decision and reason is an idempotent replay, never a second signature.
        replay = service.approve_change_request(
            ref, {"note": "first approval"}, _meta("reviewer_a"),
        ).body["data"]
        assert replay["status"] == "partially_approved"
        assert (replay["current_approvals"], replay["required_approvals"]) == (1, 2)
        assert _db(service, ref) == before
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        with pytest.raises(ApiError) as exc:
            service.approve_change_request(
                ref, {"note": "wrong second slot", "approver_role": "first"},
                _meta("reviewer_b"),
            )
        assert (exc.value.code, exc.value.http_status) == (1042, 409)
        assert _db(service, ref) == before
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        second = service.approve_change_request(
            ref, {"note": "second approval", "approver_role": "second"},
            _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert writes == [{**INITIAL_STATE, "retrieve_top_k": 20}]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        assert _db(service, ref)["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
    finally:
        service.close()


_LEGACY_RISK_SNAPSHOT = {
    "declared": "MEDIUM",
    "classified": "MEDIUM",
    "effective": "MEDIUM",
    "matched_rule": "medium-default",
    "policy_version": "risk-policy-v2",
    "required_signatures": 1,
}


def _downgrade_to_legacy_policy(
    service: FormalManagementService, ref: str, *, remove_snapshot: bool = False,
) -> None:
    """Rewrite a seeded proposal into the shape an in-flight v2 order had."""
    conn = service.connection
    if remove_snapshot:
        conn.execute("DELETE FROM handoff_proposal_risk WHERE proposal_ref = ?", (ref,))
    else:
        conn.execute(
            "UPDATE handoff_proposal_risk SET decision_json = ? WHERE proposal_ref = ?",
            (json.dumps(_LEGACY_RISK_SNAPSHOT), ref),
        )
    conn.execute(
        "UPDATE change_request SET risk_level = 'medium', required_approvals = 1 "
        "WHERE chg_code = ?",
        (ref,),
    )
    conn.commit()


def _make_legacy_single_approved(service: FormalManagementService, ref: str) -> None:
    """Build a real pre-D-1 APPROVED/1/1 order with one recorded signature."""
    conn = service.connection
    _downgrade_to_legacy_policy(service, ref)
    row = conn.execute(
        "SELECT id FROM change_request WHERE chg_code = ?", (ref,),
    ).fetchone()
    assert row is not None
    change_id = int(row[0])
    now = "2026-12-21T09:00:00+00:00"
    conn.execute(
        "INSERT INTO change_approval(change_request_id, approval_role, approver, "
        "approver_title, decision, note, decided_at) VALUES (?,?,?,?,?,?,?)",
        (change_id, "first", "reviewer_a", "quality", "approved", "legacy single sign", now),
    )
    cursor = conn.execute(
        "INSERT INTO proposal_lifecycle_event(event_code, proposal_id, event_type, actor, "
        "occurred_at, prior_status, resulting_status, detail_ref) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (f"legacy-approval:{ref}", change_id, "APPROVAL", "reviewer_a", now,
         "pending", "approved", None),
    )
    conn.execute(
        "INSERT INTO handoff_proposal_event_detail(event_id, detail_json) VALUES (?, ?)",
        (cursor.lastrowid, json.dumps({
            "role": "quality", "decision": "APPROVE", "reason": "legacy single sign",
        })),
    )
    conn.execute(
        "UPDATE change_request SET status = 'approved', current_approvals = 1 "
        "WHERE id = ?",
        (change_id,),
    )
    conn.commit()


@pytest.mark.parametrize("remove_snapshot", [False, True])
def test_d1_pending_legacy_retrieval_order_requires_two_signatures(
    tmp_path: Path, remove_snapshot: bool,
) -> None:
    """Policy upgrade floor + persistent audit: old v2/no-snapshot retrieval orders
    cannot single-sign apply and the overwritten original snapshot stays auditable.

    Cross-asserts change_request, change_approval, lifecycle events, the target
    file, executor journal, real write counter and the new floor history table.
    """
    root = tmp_path / ("legacy_no_snapshot" if remove_snapshot else "legacy_v2")
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission()])[0]
        _downgrade_to_legacy_policy(service, ref, remove_snapshot=remove_snapshot)
        legacy_raw = None if remove_snapshot else json.dumps(_LEGACY_RISK_SNAPSHOT)
        assert _raw_snapshot(service, ref) == legacy_raw
        assert _snapshot(service, ref) == (
            None if remove_snapshot else _LEGACY_RISK_SNAPSHOT
        )
        assert _db(service, ref)["floor_history"] == []

        before = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert before["status"] == "pending"
        assert before["risk_level"] == "high"
        assert (before["current_approvals"], before["required_approvals"]) == (0, 2)
        assert before["review_requirement"]["remaining_count"] == 2
        # Detail is readable before the first signature: no history yet, and the
        # original state is the legacy snapshot (or absent snapshot, but never
        # a fabricated one).
        assert list(before["approval_floor_history"]) == []
        assert before["risk_audit"]["verified"] is True
        assert before["risk_audit"]["history_count"] == 0
        assert before["risk_audit"]["current_effective"] == "MEDIUM"
        assert before["risk_audit"]["original_snapshot_present"] is (not remove_snapshot)
        assert before["risk_audit"]["original_effective"] == "MEDIUM"
        assert before["risk_audit"]["original_required_signatures"] == 1
        assert before["risk_audit"]["original_required_approvals"] == 1
        assert before["risk_audit"]["original_policy_version"] == (
            "legacy" if remove_snapshot else "risk-policy-v2"
        )

        first = service.approve_change_request(
            ref, {"note": "legacy order first sign"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert (first["current_approvals"], first["required_approvals"]) == (1, 2)
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        db = _db(service, ref)
        assert db["request"] == ("partially_approved", 1, 2, "NOT_REQUIRED")
        assert db["approvals"] == [
            ("reviewer_a", "first", "approved", "legacy order first sign"),
        ]
        assert [(event[0], event[1], event[2], event[3]) for event in db["events"]] == [
            ("APPROVAL", "reviewer_a", "pending", "partially_approved"),
        ]
        # First signature is never an implementation/archive/closeout.
        assert db["archive_count"] == 0
        assert _implementation_payloads(service, ref) == []
        assert db["events"][0][0] == "APPROVAL"
        expected_snapshot = {
            "declared": "HIGH" if remove_snapshot else "MEDIUM",
            "classified": "HIGH",
            "effective": "HIGH",
            "matched_rule": "high-risk:retrieval-config",
            "policy_version": "risk-policy-v3",
            "required_signatures": 2,
            # 当前快照带审计行链标识：删除/截断历史行或替换快照会被 get() 发现。
            "approval_floor_history_id": 1,
        }
        snapshot = _snapshot(service, ref)
        assert snapshot == expected_snapshot

        # Exactly one persistent audit row, bound to the real APPROVE event.
        assert len(db["floor_history"]) == 1
        (
            history_id, event_ref, request_id, actor, reason_code, old_present,
            old_effective, old_required_signatures, old_required_approvals,
            old_policy_version, new_effective, new_required_signatures,
            new_required_approvals, new_policy_version, occurred_at,
        ) = db["floor_history"][0]
        approval_event = db["events"][0]
        assert history_id == 1
        assert event_ref == approval_event[4]
        assert occurred_at == approval_event[5]
        assert request_id == event_ref
        assert actor == "reviewer_a"
        assert old_present == (0 if remove_snapshot else 1)
        assert old_effective == "MEDIUM"
        assert old_required_signatures == 1
        assert old_required_approvals == 1
        assert old_policy_version == ("legacy" if remove_snapshot else "risk-policy-v2")
        assert new_effective == "HIGH"
        assert new_required_signatures == 2 and new_required_approvals == 2
        assert new_policy_version == "risk-policy-v3"
        assert reason_code == (
            "current-policy-stricter" if remove_snapshot else "policy-upgrade"
        )

        # Raw row: original snapshot JSON preserved verbatim (or explicitly
        # absent), sha256 verifiable, new snapshot equals persisted current.
        raw = _floor_history_raw(service, ref)[0]
        assert raw["approval_event_ref"] == event_ref
        assert raw["reason_code"] == reason_code
        assert "D-1" in raw["reason"] and "retrieval_config" in raw["reason"]
        assert "effective MEDIUM->HIGH" in raw["reason"]
        assert "required_signatures 1->2" in raw["reason"]
        if remove_snapshot:
            assert raw["old_snapshot_source"] == "change_request"
            assert raw["old_snapshot_json"] is None and raw["old_snapshot_sha256"] is None
            assert "原记录无风险快照" in raw["reason"] and "change_request 存值" in raw["reason"]
            assert "risk-policy-v2" not in raw["reason"]
        else:
            assert raw["old_snapshot_source"] == "handoff_proposal_risk"
            assert raw["old_snapshot_json"] == legacy_raw
            assert json.loads(raw["old_snapshot_json"]) == _LEGACY_RISK_SNAPSHOT
            assert hashlib.sha256(
                raw["old_snapshot_json"].encode("utf-8"),
            ).hexdigest() == raw["old_snapshot_sha256"]
            assert "risk-policy-v2->risk-policy-v3" in raw["reason"]
            assert "原快照 effective=MEDIUM、required_signatures=1" in raw["reason"]
        assert raw["new_snapshot_json"] == _raw_snapshot(service, ref)
        assert raw["new_snapshot_json"] == json.dumps(
            expected_snapshot, ensure_ascii=False, sort_keys=True,
        )
        assert hashlib.sha256(
            raw["new_snapshot_json"].encode("utf-8"),
        ).hexdigest() == raw["new_snapshot_sha256"]

        # Store-level verified read + HTTP detail expose the same history and
        # let a caller verify the original snapshot against current state.
        history = _floor_history(service, ref)
        assert len(history) == 1
        item = history[0]
        assert item["old_snapshot"] == (
            None if remove_snapshot else _LEGACY_RISK_SNAPSHOT
        )
        assert item["old_snapshot_present"] is (not remove_snapshot)
        assert item["new_snapshot"] == expected_snapshot
        assert item["approval_event_ref"] == event_ref
        assert item["actor"] == "reviewer_a"
        assert item["old_required_signatures"] == 1
        assert item["new_required_signatures"] == 2
        assert item["old_threshold"] == 1 and item["new_threshold"] == 2
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert len(detail["approval_floor_history"]) == 1
        assert detail["approval_floor_history"][0]["new_snapshot"] == expected_snapshot
        audit = detail["risk_audit"]
        assert audit["verified"] is True and audit["history_count"] == 1
        assert audit["current_snapshot"] == expected_snapshot
        assert audit["current_effective"] == "HIGH" and audit["current_risk"] == "high"
        assert audit["current_required_signatures"] == 2
        assert audit["current_required_approvals"] == 2
        assert audit["current_policy_version"] == "risk-policy-v3"
        assert audit["original_effective"] == "MEDIUM"
        assert audit["original_risk"] == "medium"
        assert audit["original_required_signatures"] == 1
        assert audit["original_required_approvals"] == 1
        assert audit["original_policy_version"] == (
            "legacy" if remove_snapshot else "risk-policy-v2"
        )
        assert audit["original_snapshot"] == (
            None if remove_snapshot else _LEGACY_RISK_SNAPSHOT
        )
        assert audit["original_snapshot_present"] is (not remove_snapshot)
        assert audit["original_snapshot_source"] == (
            "change_request" if remove_snapshot else "handoff_proposal_risk"
        )

        history_before_second = db["floor_history"]
        second = service.approve_change_request(
            ref, {"note": "legacy order second sign"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert writes == [{**INITIAL_STATE, "retrieve_top_k": 20}]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        db_after = _db(service, ref)
        assert db_after["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
        # Second signature/apply must not append a second audit row or rewrite
        # the original snapshot; the history is append-once.
        assert db_after["floor_history"] == history_before_second
        assert _snapshot(service, ref) == expected_snapshot
        assert len(_floor_history(service, ref)) == 1
        assert db_after["archive_count"] == 0
        assert [event[0] for event in db_after["events"]] == [
            "APPROVAL", "APPROVAL", "IMPLEMENTATION", "IMPLEMENTATION",
        ]
        assert [approval[:3] for approval in db_after["approvals"]] == [
            ("reviewer_a", "first", "approved"),
            ("reviewer_b", "second", "approved"),
        ]

        # Replays after APPLIED append no event/approval/audit row and never
        # write the target again.
        before_replay = _db(service, ref)
        replay = service.approve_change_request(
            ref, {"note": "replay after applied"}, _meta("reviewer_b"),
        ).body["data"]
        assert replay["status"] == "APPLIED"
        assert _db(service, ref) == before_replay
        assert _snapshot(service, ref) == expected_snapshot
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert writes == [{**INITIAL_STATE, "retrieve_top_k": 20}]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
    finally:
        service.close()


def test_concurrent_change_request_details_share_connection_safely(tmp_path: Path) -> None:
    """The unified page loads all proposal details in parallel.

    The formal service shares one host-owned SQLite connection; its detail
    override must hold the service RLock across the post-base formal reads.
    Before that guard, a browser load of the three historical proposals could
    raise ``sqlite3.InterfaceError: bad parameter or other API misuse``.
    """
    root = tmp_path / "concurrent"
    target = _target(root)
    service, _ = _open(root, target)
    try:
        refs = _seed(service, root / "evidence", [
            _submission("PROP-CONC-1"),
            _submission("PROP-CONC-2"),
            _submission("PROP-CONC-3"),
        ])
        assert len(refs) == 3
        workers = 8
        barrier = threading.Barrier(workers)

        def fetch(index: int) -> str:
            barrier.wait(timeout=10)
            result = service.get_change_request(
                refs[index % len(refs)], _meta("reviewer_a"),
            )
            data = result.body["data"]
            assert data["chg_id"] == refs[index % len(refs)]
            assert isinstance(data["timeline"], list)
            return data["chg_id"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            got = list(pool.map(fetch, range(24)))
        assert sorted(set(got)) == sorted(refs)
    finally:
        service.close()


def test_event_list_exposes_closeout_fields_and_viewer_cannot_ack(tmp_path: Path) -> None:
    """R1: list fields feed the restored event list; viewer is read-only."""
    root = tmp_path / "event-list"
    target = _target(root)
    service, _ = _open(root, target)
    try:
        _seed(service, root / "evidence", [_submission("PROP-EVT-1")])
        listing = service.list_events({}, _meta("viewer_user", role="viewer")).body["data"]
        assert listing["total"] == 1
        item = listing["items"][0]
        assert item["event_id"] == "EVENT-FC"
        assert item["status"] == "open"
        assert item["created_at"] == "2026-12-21"
        assert {"run_id", "run_code", "verification_run_id", "closed_at", "metric_name"} <= set(item)
        assert item["verification_run_id"] is None and item["closed_at"] is None

        with pytest.raises(ApiError) as caught:
            service.ack_event(
                "EVENT-FC", {"action": "close"}, _meta("viewer_user", role="viewer"),
            )
        assert caught.value.code == 1004
        row = service.connection.execute(
            "SELECT status, verification_run_id, closed_at FROM event WHERE event_code = ?",
            ("EVENT-FC",),
        ).fetchone()
        assert tuple(row) == ("open", None, None)
    finally:
        service.close()


def test_p02_get_rejects_tampered_floor_history_original_sha_and_event(tmp_path: Path) -> None:
    """get()/detail cross-verify event -> history row -> current snapshot.

    A signature whose raise produced one history row must stay verifiable:
    rewriting the change_request threshold, current snapshot, original snapshot
    bytes/sha, new snapshot, actor/event reference or deleting the audit row is
    rejected instead of silently falling back to the overwritten snapshot.
    """
    root = tmp_path / "p02_tamper"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-TAMPER")])[0]
        _downgrade_to_legacy_policy(service, ref)
        service.approve_change_request(
            ref, {"note": "tamper baseline sign"}, _meta("reviewer_a"),
        )
        good_snapshot = _raw_snapshot(service, ref)
        good_history = _floor_history_raw(service, ref)
        good_db = _db(service, ref)
        assert len(good_history) == 1
        assert good_history[0]["history_id"] == 1
        assert json.loads(str(good_snapshot))["approval_floor_history_id"] == 1
        assert _floor_history(service, ref)[0]["new_snapshot"] == json.loads(str(good_snapshot))
        event_row = service.connection.execute(
            "SELECT e.id, d.detail_json FROM proposal_lifecycle_event e "
            "JOIN change_request r ON r.id = e.proposal_id "
            "LEFT JOIN handoff_proposal_event_detail d ON d.event_id = e.id "
            "WHERE r.chg_code = ? AND e.event_code = ?",
            (ref, good_history[0]["approval_event_ref"]),
        ).fetchone()
        assert event_row is not None and event_row[1] is not None
        good_event_id, good_detail_json = int(event_row[0]), str(event_row[1])

        def restore() -> None:
            conn = service.connection
            conn.execute(
                "DELETE FROM handoff_proposal_approval_floor_history WHERE proposal_ref = ?",
                (ref,),
            )
            columns = ", ".join(_FLOOR_HISTORY_RAW_COLUMNS)
            marks = ", ".join("?" for _ in _FLOOR_HISTORY_RAW_COLUMNS)
            for row in good_history:
                conn.execute(
                    f"INSERT INTO handoff_proposal_approval_floor_history ({columns}) "
                    f"VALUES ({marks})",
                    tuple(row[name] for name in _FLOOR_HISTORY_RAW_COLUMNS),
                )
            conn.execute(
                "UPDATE handoff_proposal_risk SET decision_json = ? WHERE proposal_ref = ?",
                (good_snapshot, ref),
            )
            conn.execute(
                "UPDATE change_request SET risk_level = 'high', required_approvals = 2 "
                "WHERE chg_code = ?", (ref,),
            )
            conn.execute(
                "DELETE FROM handoff_proposal_event_detail WHERE event_id = ?",
                (good_event_id,),
            )
            conn.execute(
                "INSERT INTO handoff_proposal_event_detail (event_id, detail_json) VALUES (?, ?)",
                (good_event_id, good_detail_json),
            )
            conn.commit()

        def tamper_history(column: str, value: object) -> None:
            service.connection.execute(
                f"UPDATE handoff_proposal_approval_floor_history SET {column} = ? "
                "WHERE proposal_ref = ?", (value, ref),
            )
            service.connection.commit()

        def assert_rejected(match: str) -> None:
            with pytest.raises(ProposalPersistenceError, match=match):
                service._formal_store.get(ref)
            with pytest.raises(ProposalPersistenceError, match=match):
                service.get_change_request(ref, _meta("reviewer_a"))
            with pytest.raises(ProposalPersistenceError, match=match):
                service._formal_store.get_risk_audit(ref)

        # 1) Current snapshot / change_request drift was already rejected before
        #    the audit existed; the raised threshold must keep that invariant.
        service.connection.execute(
            "UPDATE change_request SET required_approvals = 1 WHERE chg_code = ?", (ref,),
        )
        service.connection.commit()
        assert_rejected("禁止改写既定会签门槛")
        restore()
        service.connection.execute(
            "UPDATE handoff_proposal_risk SET decision_json = ? WHERE proposal_ref = ?",
            (json.dumps({**json.loads(str(good_snapshot)), "required_signatures": 3}), ref),
        )
        service.connection.commit()
        assert_rejected("禁止改写既定会签门槛")
        restore()

        # 2) Original snapshot bytes, sha and recorded old fields must agree.
        tampered_old = json.dumps({**_LEGACY_RISK_SNAPSHOT, "effective": "HIGH"})
        tamper_history("old_snapshot_json", tampered_old)
        assert_rejected("原快照摘要不一致")
        restore()
        tamper_history("old_snapshot_sha256", "0" * 64)
        assert_rejected("原快照摘要不一致")
        restore()
        tamper_history(
            "old_snapshot_sha256",
            hashlib.sha256(tampered_old.encode("utf-8")).hexdigest(),
        )
        tamper_history("old_snapshot_json", tampered_old)
        assert_rejected("原快照与记录字段不一致")
        restore()
        tamper_history("old_snapshot_present", 0)
        assert_rejected("缺少原快照存在性依据")
        restore()

        # 3) New snapshot bytes/sha/rows and the event -> audit row chain.
        tampered_new = json.dumps({**json.loads(str(good_snapshot)), "required_signatures": 1})
        tamper_history("new_snapshot_json", tampered_new)
        assert_rejected("新快照摘要不一致")
        restore()
        tamper_history(
            "new_snapshot_sha256",
            hashlib.sha256(tampered_new.encode("utf-8")).hexdigest(),
        )
        tamper_history("new_snapshot_json", tampered_new)
        # sha matches the tampered bytes now, but columns/current snapshot disagree.
        assert_rejected("新快照与记录字段不一致")
        restore()
        tamper_history("approval_event_ref", "proposal-event:" + "0" * 32)
        assert_rejected("缺少对应的审批事件依据")
        restore()
        tamper_history("actor", "reviewer_b")
        assert_rejected("与审批事件事实不一致")
        restore()
        # Deleting the detail row behind the approval event breaks the event basis.
        service.connection.execute(
            "DELETE FROM handoff_proposal_event_detail WHERE event_id = ("
            "SELECT e.id FROM proposal_lifecycle_event e "
            "JOIN change_request r ON r.id = e.proposal_id "
            "WHERE r.chg_code = ? AND e.event_code = ?)",
            (ref, good_history[0]["approval_event_ref"]),
        )
        service.connection.commit()
        assert_rejected("只能由批准事件触发")
        restore()

        # 4) Deleting the audit history while the raised snapshot carries its
        #    chain id must fail closed, not degrade to an unverifiable snapshot.
        service.connection.execute(
            "DELETE FROM handoff_proposal_approval_floor_history WHERE proposal_ref = ?",
            (ref,),
        )
        service.connection.commit()
        assert_rejected("会签门槛审计历史缺失")
        restore()

        # Restored baseline is again fully readable and unchanged.
        assert _db(service, ref) == good_db
        assert _raw_snapshot(service, ref) == good_snapshot
        audit = service.get_change_request(ref, _meta("reviewer_a")).body["data"]["risk_audit"]
        assert audit["verified"] is True and audit["history_count"] == 1
        assert audit["original_snapshot"] == _LEGACY_RISK_SNAPSHOT
        assert audit["original_required_signatures"] == 1
        assert audit["current_snapshot"] == json.loads(str(good_snapshot))
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
    finally:
        service.close()


def test_p02_second_floor_raise_chains_history_and_keeps_original_snapshot(
    tmp_path: Path,
) -> None:
    """A later stricter threshold (e.g. config floor raised while a v2 order is
    partially signed) appends a second chained audit row: row 2's old snapshot
    is row 1's new snapshot, while the original v2 snapshot remains row 1's old
    snapshot. Truncating either row is rejected by get()."""
    root = tmp_path / "p02_chain"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-CHAIN")])[0]
        _downgrade_to_legacy_policy(service, ref)
        # First raise: the store floor is 2 at enqueue/sign time (stored
        # required_approvals prepared accordingly), while the frozen v2
        # snapshot still says MEDIUM/1.  The lifecycle floor stays 1 so the
        # first signature produces PENDING/1-of-2.
        from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision
        service._formal_store.required_signatures = 2
        service.connection.execute(
            "UPDATE change_request SET required_approvals = 2 WHERE chg_code = ?", (ref,),
        )
        service.connection.commit()
        first = service._formal_lifecycle.record_approval(
            ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
            reason="chain first sign",
        )
        service.connection.commit()
        assert first.record.status is ProposalStatus.PENDING
        first_history = _floor_history_raw(service, ref)
        first_snapshot = _raw_snapshot(service, ref)
        assert len(first_history) == 1
        assert json.loads(str(first_snapshot))["approval_floor_history_id"] == 1
        assert first_history[0]["reason_code"] == "policy-upgrade"
        assert first_history[0]["reason"].find("required_signatures 1->2") >= 0
        assert (first.record.risk_snapshot or {}).get("approval_floor_history_id") == 1

        # A stricter stored threshold appears while the partially-signed order
        # is still pending (e.g. global required_signatures floor raised from 2
        # to 3). The stored row is advanced with the floor, matching get()'s
        # check max(configured floor, snapshot threshold).
        service._formal_store.required_signatures = 3
        service.connection.execute(
            "UPDATE change_request SET required_approvals = 3 WHERE chg_code = ?", (ref,),
        )
        service.connection.commit()
        record = service._formal_store.get(ref)
        assert record is not None and record.risk_snapshot is not None
        updated = service._formal_store._raise_pending_approval_floor(
            record, actor_id="policy_admin", request_id="manual-reconcile-1",
        )
        service.connection.commit()
        assert updated is not None
        assert updated["required_signatures"] == 3
        assert updated["approval_floor_history_id"] == 2

        history = _floor_history(service, ref)
        assert [item["history_id"] for item in history] == [1, 2]
        # Chain: original -> row1 new -> row2 new; original stays readable.
        assert history[0]["old_snapshot"] == _LEGACY_RISK_SNAPSHOT
        assert history[0]["old_snapshot_present"] is True
        assert history[0]["new_snapshot"] == json.loads(str(first_snapshot))
        assert history[1]["old_snapshot"] == history[0]["new_snapshot"]
        assert history[1]["old_snapshot_present"] is True
        assert history[1]["new_snapshot"] == json.loads(str(_raw_snapshot(service, ref)))
        assert history[1]["reason_code"] == "configured-floor"
        assert "floor=3" in history[1]["reason"]
        assert "required_signatures 2->3" in history[1]["reason"]
        assert history[1]["actor"] == "policy_admin"
        assert history[1]["request_id"] == "manual-reconcile-1"
        assert history[1]["approval_event_ref"] == f"manual-floor-reconcile:{ref}:to-3"

        chain_raw = _floor_history_raw(service, ref)
        assert json.loads(chain_raw[1]["old_snapshot_json"]) == json.loads(str(first_snapshot))
        assert hashlib.sha256(
            chain_raw[1]["old_snapshot_json"].encode("utf-8"),
        ).hexdigest() == chain_raw[1]["old_snapshot_sha256"]
        assert chain_raw[0]["old_snapshot_json"] == json.dumps(_LEGACY_RISK_SNAPSHOT)
        db = _db(service, ref)
        assert db["request"] == ("partially_approved", 1, 3, "NOT_REQUIRED")
        assert len(db["floor_history"]) == 2
        assert db["archive_count"] == 0
        assert _target_state(target) == INITIAL_STATE and writes == [] and _journal(target) == []
        audit = service.get_change_request(
            ref, _meta("reviewer_a"),
        ).body["data"]["risk_audit"]
        assert audit["verified"] is True and audit["history_count"] == 2
        assert audit["original_snapshot"] == _LEGACY_RISK_SNAPSHOT
        assert audit["original_effective"] == "MEDIUM"
        assert audit["current_snapshot"] == json.loads(str(_raw_snapshot(service, ref)))
        assert audit["current_required_signatures"] == 3

        # Truncating the newest row: snapshot chain marker no longer matches.
        service.connection.execute(
            "DELETE FROM handoff_proposal_approval_floor_history WHERE history_id = 2",
        )
        service.connection.commit()
        with pytest.raises(ProposalPersistenceError, match="禁止改写会签门槛审计后的当前风险快照"):
            service._formal_store.get(ref)
        marks = ", ".join("?" for _ in _FLOOR_HISTORY_RAW_COLUMNS)
        columns = ", ".join(_FLOOR_HISTORY_RAW_COLUMNS)
        service.connection.execute(
            f"INSERT INTO handoff_proposal_approval_floor_history ({columns}) VALUES ({marks})",
            tuple(chain_raw[1][name] for name in _FLOOR_HISTORY_RAW_COLUMNS),
        )
        service.connection.commit()
        assert service._formal_store.get(ref) is not None

        # Truncating the oldest row leaves a dangling predecessor marker.
        service.connection.execute(
            "DELETE FROM handoff_proposal_approval_floor_history WHERE history_id = 1",
        )
        service.connection.commit()
        with pytest.raises(ProposalPersistenceError, match="快照链缺少前序记录"):
            service._formal_store.get(ref)
        service.connection.execute(
            f"INSERT INTO handoff_proposal_approval_floor_history ({columns}) VALUES ({marks})",
            tuple(chain_raw[0][name] for name in _FLOOR_HISTORY_RAW_COLUMNS),
        )
        service.connection.commit()
        restored = service.get_change_request(
            ref, _meta("reviewer_a"),
        ).body["data"]["risk_audit"]
        assert restored["verified"] is True and restored["history_count"] == 2
        assert restored["original_snapshot"] == _LEGACY_RISK_SNAPSHOT
        assert restored["current_required_signatures"] == 3
    finally:
        service.close()


def test_p02_stored_threshold_cannot_be_bypassed_by_stale_snapshot(tmp_path: Path) -> None:
    """Stored change_request.required_approvals is part of the approval fact.

    If the configured floor is raised from 2 to 3 while an order is in flight,
    the stale HIGH/2 snapshot must not let two signatures approve it: the
    second sign stays pending, one configured-floor audit row is appended, and
    implementation registration requires three distinct-role signatures.
    """
    roster = ApprovalRoster(approvers=(
        Approver("reviewer_a", "quality"),
        Approver("reviewer_b", "operations"),
        Approver("reviewer_c", "security"),
    ))
    root = tmp_path / "p02_stored_floor"
    target = _target(root)
    service, router = _open(root, target, roster=roster)
    writes = _instrument(router)
    try:
        from openkb_eval.evolve.proposal_lifecycle import (
            ApprovalDecision,
            ProposalLifecycleError,
        )
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-STORED-FLOOR")])[0]
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        first = service._formal_lifecycle.record_approval(
            ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
            reason="stored floor first",
        )
        service.connection.commit()
        assert first.record.status is ProposalStatus.PENDING
        db = _db(service, ref)
        assert db["request"] == ("partially_approved", 1, 2, "NOT_REQUIRED")
        assert db["floor_history"] == []
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _target_state(target) == INITIAL_STATE and writes == [] and _journal(target) == []

        # Global/configured floor raised from 2 to 3 while the order is pending.
        # get() accepts it because max(configured floor=3, snapshot 2) == stored 3.
        service._formal_store.required_signatures = 3
        service.connection.execute(
            "UPDATE change_request SET required_approvals = 3 WHERE chg_code = ?", (ref,),
        )
        service.connection.commit()
        assert service._formal_store.get(ref) is not None

        second = service._formal_lifecycle.record_approval(
            ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
            reason="stored floor second",
        )
        service.connection.commit()
        # Stale snapshot says HIGH/2, stored required_approvals=3: 2 signatures
        # must not reach APPROVED; the same transaction appends one audit row
        # that raises the snapshot to 3.
        assert second.record.status is ProposalStatus.PENDING
        assert (second.record.risk_snapshot or {}).get("required_signatures") == 3
        assert (second.record.risk_snapshot or {}).get("approval_floor_history_id") == 1
        db2 = _db(service, ref)
        assert db2["request"] == ("partially_approved", 2, 3, "NOT_REQUIRED")
        assert db2["approvals"] == [
            ("reviewer_a", "first", "approved", "stored floor first"),
            ("reviewer_b", "second", "approved", "stored floor second"),
        ]
        assert [event[0] for event in db2["events"]] == ["APPROVAL", "APPROVAL"]
        assert len(db2["floor_history"]) == 1
        history = _floor_history(service, ref)
        assert history[0]["reason_code"] == "configured-floor"
        assert "floor=3" in history[0]["reason"]
        assert "required_signatures 2->3" in history[0]["reason"]
        assert history[0]["old_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        assert history[0]["old_required_signatures"] == 2
        # The stored row already carried the new configured floor before the raise.
        assert history[0]["old_required_approvals"] == 3
        assert history[0]["new_required_signatures"] == 3
        audit = service.get_change_request(ref, _meta("reviewer_a")).body["data"]["risk_audit"]
        assert audit["verified"] is True and audit["history_count"] == 1
        assert audit["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        assert audit["original_required_signatures"] == 2
        assert audit["current_required_signatures"] == 3
        assert _target_state(target) == INITIAL_STATE and writes == [] and _journal(target) == []

        # The order is still partially signed, so implementation registration is
        # rejected by the state gate before any execution can be attempted.
        with pytest.raises(ProposalLifecycleError) as fact:
            service._formal_lifecycle.register_implementation_request(
                ref, actor_id="executor", request_id="stored-floor-impl",
            )
        assert fact.value.error_code == "PROPOSAL_STATE_CONFLICT"
        assert _db(service, ref)["request"] == ("partially_approved", 2, 3, "NOT_REQUIRED")

        # A third distinct-role signature completes approval; only then may the
        # implementation request be registered. No second audit row is added.
        third = service._formal_lifecycle.record_approval(
            ref, actor_id="reviewer_c", decision=ApprovalDecision.APPROVE,
            reason="stored floor third",
        )
        service.connection.commit()
        assert third.record.status is ProposalStatus.APPROVED
        assert (third.record.risk_snapshot or {}).get("required_signatures") == 3
        db3 = _db(service, ref)
        assert db3["request"] == ("approved", 3, 3, "NOT_REQUIRED")
        assert db3["floor_history"] == db2["floor_history"]
        assert [event[0] for event in db3["events"]] == [
            "APPROVAL", "APPROVAL", "APPROVAL",
        ]
        registered = service._formal_lifecycle.register_implementation_request(
            ref, actor_id="executor", request_id="stored-floor-impl",
        )
        service.connection.commit()
        assert registered.created is True
        db4 = _db(service, ref)
        assert db4["request"] == ("approved", 3, 3, "NOT_REQUIRED")
        assert [event[0] for event in db4["events"]] == [
            "APPROVAL", "APPROVAL", "APPROVAL", "IMPLEMENTATION",
        ]
        assert db4["floor_history"] == db2["floor_history"]
        assert len(_floor_history(service, ref)) == 1
        assert _target_state(target) == INITIAL_STATE and writes == [] and _journal(target) == []
    finally:
        service.close()


def test_p02_approved_stored_floor_blocks_implementation_registration(tmp_path: Path) -> None:
    """An APPROVED row carrying only 2 signatures while stored required is 3
    (legacy/manual anomalous state) is rejected by the lifecycle approval-fact
    gate too, not only by formal_server; no audit row is invented for a
    terminal order and the target stays untouched."""
    roster = ApprovalRoster(approvers=(
        Approver("reviewer_a", "quality"),
        Approver("reviewer_b", "operations"),
        Approver("reviewer_c", "security"),
    ))
    root = tmp_path / "p02_approved_stored_floor"
    target = _target(root)
    service, router = _open(root, target, roster=roster)
    writes = _instrument(router)
    try:
        from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-APPROVED-FLOOR")])[0]
        # Configured floor 3 was persisted at enqueue time, but the frozen
        # snapshot still says HIGH/2; then two approvals were recorded manually
        # (anomalous legacy state, no _raise path ran).
        service._formal_store.required_signatures = 3
        conn = service.connection
        conn.execute(
            "UPDATE change_request SET required_approvals = 3 WHERE chg_code = ?", (ref,),
        )
        change_id = int(conn.execute(
            "SELECT id FROM change_request WHERE chg_code = ?", (ref,),
        ).fetchone()[0])
        now = "2026-12-21T09:00:00+00:00"
        for index, (actor, slot, role) in enumerate((
            ("reviewer_a", "first", "quality"),
            ("reviewer_b", "second", "operations"),
        )):
            conn.execute(
                "INSERT INTO change_approval(change_request_id, approval_role, approver, "
                "approver_title, decision, note, decided_at) VALUES (?,?,?,?,?,?,?)",
                (change_id, slot, actor, role, "approved", f"manual {slot}", now),
            )
            cursor = conn.execute(
                "INSERT INTO proposal_lifecycle_event(event_code, proposal_id, event_type, "
                "actor, occurred_at, prior_status, resulting_status, detail_ref) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"manual-approval:{ref}:{index}", change_id, "APPROVAL", actor, now,
                    "pending" if index == 0 else "partially_approved",
                    "partially_approved" if index == 0 else "approved", None,
                ),
            )
            conn.execute(
                "INSERT INTO handoff_proposal_event_detail(event_id, detail_json) VALUES (?, ?)",
                (cursor.lastrowid, json.dumps({
                    "role": role, "decision": "APPROVE", "reason": f"manual {slot}",
                })),
            )
        conn.execute(
            "UPDATE change_request SET status = 'approved', current_approvals = 2 WHERE id = ?",
            (change_id,),
        )
        conn.commit()

        record = service._formal_store.get(ref)
        assert record is not None and record.status is ProposalStatus.APPROVED
        # get() accepts the row: max(configured floor 3, snapshot 2) == stored 3.
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        db = _db(service, ref)
        assert db["request"] == ("approved", 2, 3, "NOT_REQUIRED")
        assert [event[0] for event in db["events"]] == ["APPROVAL", "APPROVAL"]
        assert db["floor_history"] == [] and db["archive_count"] == 0

        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["approval_fact"]["valid"] is False
        assert detail["approval_fact"]["error_code"] == "APPROVAL_FACT_INVALID"
        assert detail["allowed_actions"] == []
        assert detail["implementation_result"]["status"] != "APPLIED"
        assert detail["risk_audit"]["history_count"] == 0

        with pytest.raises(ProposalLifecycleError) as caught:
            service._formal_lifecycle.register_implementation_request(
                ref, actor_id="executor", request_id="manual-impl",
            )
        assert caught.value.error_code == "APPROVAL_FACT_INVALID"
        with pytest.raises(ProposalLifecycleError) as again:
            service._formal_lifecycle.register_implementation_request(
                ref, actor_id="executor", request_id="manual-impl",
            )
        assert again.value.error_code == "APPROVAL_FACT_INVALID"
        assert _db(service, ref) == db
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _floor_history(service, ref) == []
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []

        # Terminal orders are never raised or audited as if they were pending.
        assert service._formal_store._raise_pending_approval_floor(record) is None
        assert _db(service, ref) == db
    finally:
        service.close()


def test_d1_legacy_approved_single_sign_is_blocked_from_recovery_and_resume(
    tmp_path: Path,
) -> None:
    """An old APPROVED/1/1 order must not be silently applied by restart or resume.

    Also proves the audit/approval-fact boundary: recovery, resume, duplicate
    approval, exact replay and store/lifecycle attempts append zero approvals,
    zero lifecycle events, zero floor-history rows and zero target writes.
    """
    root = tmp_path / "legacy_approved"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission()])[0]
        _make_legacy_single_approved(service, ref)
        legacy_snapshot = dict(_LEGACY_RISK_SNAPSHOT)
        legacy_raw = _raw_snapshot(service, ref)
        assert json.loads(str(legacy_raw)) == legacy_snapshot
        before = _db(service, ref)
        assert before["request"] == ("approved", 1, 1, "NOT_REQUIRED")
        assert before["approvals"] == [
            ("reviewer_a", "first", "approved", "legacy single sign"),
        ]
        assert [(event[0], event[1], event[2], event[3]) for event in before["events"]] == [
            ("APPROVAL", "reviewer_a", "pending", "approved"),
        ]
        assert before["floor_history"] == [] and before["archive_count"] == 0
        assert _implementation_payloads(service, ref) == []

        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["status"] == "approved"
        # Display projects the current-policy effective floor (high/2) while the
        # stored historical row remains APPROVED/1/1 and is never rewritten.
        assert detail["risk_level"] == "high"
        assert detail["required_approvals"] == 2
        assert detail["allowed_actions"] == []
        assert detail["approval_fact"]["valid"] is False
        assert detail["approval_fact"]["error_code"] == "APPROVAL_FACT_INVALID"
        assert detail["pending_disposition"].startswith("APPROVAL_FACT_INVALID")
        assert detail["implementation_result"]["status"] != "APPLIED"
        assert list(detail["approval_floor_history"]) == []
        assert detail["risk_audit"]["verified"] is True
        assert detail["risk_audit"]["history_count"] == 0
        assert detail["risk_audit"]["original_snapshot"] == legacy_snapshot
        assert detail["risk_audit"]["original_snapshot_present"] is True
        assert detail["risk_audit"]["original_policy_version"] == "risk-policy-v2"
        assert _db(service, ref) == before
        assert _raw_snapshot(service, ref) == legacy_raw

        # Startup recovery must preserve the old signatures and leave the target
        # untouched; it must not treat the stored APPROVED row as executable.
        service.recover_approved()
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        assert _db(service, ref) == before
        assert _raw_snapshot(service, ref) == legacy_raw
        assert _snapshot(service, ref) == legacy_snapshot

        with pytest.raises(ApiError) as caught:
            service.resume_change_request(ref, {}, _meta("reviewer_a"))
        assert caught.value.http_status == 409
        assert "APPROVAL_FACT_INVALID" in caught.value.message
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        assert _db(service, ref) == before
        assert _raw_snapshot(service, ref) == legacy_raw
        assert _snapshot(service, ref) == legacy_snapshot

        # Duplicate approval / replay through the HTTP service is a read-only
        # view of the already approved order: it changes no signature, event,
        # audit row or target content.
        for actor, note in (
            ("reviewer_b", "duplicate approval by second reviewer"),
            ("reviewer_a", "replay approval by first reviewer"),
        ):
            replay_view = service.approve_change_request(
                ref, {"note": note}, _meta(actor),
            ).body["data"]
            assert replay_view["status"] == "approved", actor
            assert _db(service, ref) == before, actor
            assert _raw_snapshot(service, ref) == legacy_raw, actor
            assert _target_state(target) == INITIAL_STATE, actor
            assert writes == [] and _journal(target) == [], actor

        # Store/lifecycle boundary: exact replay is read-only; a changed note,
        # a second signer, implementation registration or refresh cannot use
        # the old single-signature fact to advance/apply the order.
        from openkb_eval.evolve.proposal_lifecycle import (
            ApprovalDecision,
            ProposalLifecycleError,
        )
        replay = service._formal_lifecycle.record_approval(
            ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
            reason="legacy single sign",
        )
        assert replay.created is False
        assert _db(service, ref) == before
        with pytest.raises(ProposalLifecycleError) as conflict:
            service._formal_lifecycle.record_approval(
                ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
                reason="changed note",
            )
        assert conflict.value.error_code == "APPROVAL_CONFLICT"
        with pytest.raises(ProposalLifecycleError) as state_conflict:
            service._formal_lifecycle.record_approval(
                ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
                reason="second signer",
            )
        assert state_conflict.value.error_code == "PROPOSAL_STATE_CONFLICT"
        assert _db(service, ref) == before
        assert _raw_snapshot(service, ref) == legacy_raw

        with pytest.raises(ProposalLifecycleError) as lifecycle_caught:
            service._formal_lifecycle.register_implementation_request(
                ref, actor_id="executor", request_id="legacy-direct-apply",
            )
        assert lifecycle_caught.value.error_code == "APPROVAL_FACT_INVALID"
        with pytest.raises(ProposalLifecycleError) as refresh_caught:
            service._formal_lifecycle.refresh_implementation(
                ref, actor_id="executor", request_id="legacy-direct-apply",
            )
        assert refresh_caught.value.error_code == "IMPLEMENTATION_NOT_FOUND"
        # Terminal guard inside the store: even a direct floor attempt is a no-op.
        assert service._formal_store._raise_pending_approval_floor(
            service._formal_store.get(ref),
        ) is None
        assert _db(service, ref) == before
        assert _raw_snapshot(service, ref) == legacy_raw
        assert _snapshot(service, ref) == legacy_snapshot
        assert _floor_history(service, ref) == []
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
    finally:
        service.close()


_CURRENT_RETRIEVAL_SNAPSHOT = {
    "declared": "HIGH",
    "classified": "HIGH",
    "effective": "HIGH",
    "matched_rule": "high-risk:retrieval-config",
    "policy_version": "risk-policy-v3",
    "required_signatures": 2,
}


def test_p02_new_order_first_sign_zero_write_and_no_floor_audit(tmp_path: Path) -> None:
    """New order under current policy: first sign is 1/2 with zero writes and
    zero floor-history rows; only the second signature applies exactly once."""
    root = tmp_path / "p02_new_order"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-NEW")])[0]
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _raw_snapshot(service, ref) == json.dumps(
            _CURRENT_RETRIEVAL_SNAPSHOT, ensure_ascii=False, sort_keys=True,
        )
        initial = _db(service, ref)
        assert initial["request"] == ("pending", 0, 2, "NOT_REQUIRED")
        assert initial["approvals"] == [] and initial["events"] == []
        assert initial["floor_history"] == [] and initial["archive_count"] == 0
        audit_initial = service.get_change_request(
            ref, _meta("reviewer_a"),
        ).body["data"]["risk_audit"]
        assert audit_initial["history"] == [] and audit_initial["history_count"] == 0
        assert audit_initial["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        assert audit_initial["current_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        assert audit_initial["original_snapshot_present"] is True
        assert audit_initial["original_snapshot_source"] == "handoff_proposal_risk"
        assert audit_initial["verified"] is True

        first = service.approve_change_request(
            ref, {"note": "new order first sign"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert (first["current_approvals"], first["required_approvals"]) == (1, 2)
        db = _db(service, ref)
        assert db["request"] == ("partially_approved", 1, 2, "NOT_REQUIRED")
        assert db["approvals"] == [
            ("reviewer_a", "first", "approved", "new order first sign"),
        ]
        assert [(event[0], event[1], event[2], event[3]) for event in db["events"]] == [
            ("APPROVAL", "reviewer_a", "pending", "partially_approved"),
        ]
        # No implementation event, no archive/closeout, no target write, no audit.
        assert _implementation_payloads(service, ref) == []
        assert db["archive_count"] == 0
        assert db["floor_history"] == []
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        assert len(_floor_history(service, ref)) == 0
        detail_first = service.get_change_request(
            ref, _meta("reviewer_a"),
        ).body["data"]
        assert list(detail_first["approval_floor_history"]) == []
        assert detail_first["risk_audit"]["history_count"] == 0
        assert detail_first["risk_audit"]["current_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT

        second = service.approve_change_request(
            ref, {"note": "new order second sign"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        applied_state = {**INITIAL_STATE, "retrieve_top_k": 20}
        assert _target_state(target) == applied_state
        assert writes == [applied_state]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        db_after = _db(service, ref)
        assert db_after["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
        assert db_after["approvals"] == [
            ("reviewer_a", "first", "approved", "new order first sign"),
            ("reviewer_b", "second", "approved", "new order second sign"),
        ]
        assert [event[0] for event in db_after["events"]] == [
            "APPROVAL", "APPROVAL", "IMPLEMENTATION", "IMPLEMENTATION",
        ]
        assert db_after["floor_history"] == []
        assert db_after["archive_count"] == 0
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert len(_floor_history(service, ref)) == 0
        audit_after = service.get_change_request(
            ref, _meta("reviewer_b"),
        ).body["data"]["risk_audit"]
        assert audit_after["history_count"] == 0 and audit_after["verified"] is True
        assert audit_after["original_snapshot"] == audit_after["current_snapshot"]
        assert audit_after["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT

        # Replaying an approval after APPLIED is read-only for approvals/events/
        # audit/target; no additional write occurs.
        before_replay = _db(service, ref)
        replay = service.approve_change_request(
            ref, {"note": "new order replay"}, _meta("reviewer_b"),
        ).body["data"]
        assert replay["status"] == "APPLIED"
        assert _db(service, ref) == before_replay
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert len(_floor_history(service, ref)) == 0
        assert _target_state(target) == applied_state
        assert writes == [applied_state] and len(_journal(target)) == 1
    finally:
        service.close()


def test_p02_valid_double_sign_incident_recovery_and_receipt_idempotency(
    tmp_path: Path,
) -> None:
    """A valid 2/2 approved order with an APPROVED_NOT_CONFIRMED_APPLIED incident
    (receipt missing) must recover exactly once on cold start: one real target
    write, one APPLIED receipt, zero new approvals/events/floor-history rows and
    no second write on repeated recovery or approval replay."""
    root = tmp_path / "p02_incident_recovery"
    target = _target(root)
    service, router = _open(root, target)
    flaky = _flaky(router)
    applied_state = {**INITIAL_STATE, "retrieve_top_k": 20}
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-P02-RECOVER")])[0]
        service.approve_change_request(
            ref, {"note": "first valid sign"}, _meta("reviewer_a"),
        )
        with pytest.raises(ApiError) as exc:
            service.approve_change_request(
                ref, {"note": "second valid sign"}, _meta("reviewer_b"),
            )
        assert (exc.value.code, exc.value.http_status) == (3001, 409)
        incident = exc.value.data["incident"]
        assert incident["state"] == "APPROVED_NOT_CONFIRMED_APPLIED"
        assert incident["event_type"] == "IMPLEMENTATION_BLOCKED"

        # Valid double signature is persisted, but the failed write left the
        # order approved (never faked APPLIED), target unchanged and journal
        # with one pending apply operation.
        failed = _db(service, ref)
        assert failed["request"] == ("approved", 2, 2, "NOT_REQUIRED")
        assert failed["approvals"] == [
            ("reviewer_a", "first", "approved", "first valid sign"),
            ("reviewer_b", "second", "approved", "second valid sign"),
        ]
        assert [(event[0], event[2], event[3]) for event in failed["events"]] == [
            ("APPROVAL", "pending", "partially_approved"),
            ("APPROVAL", "partially_approved", "approved"),
            ("IMPLEMENTATION", "approved", "approved"),
        ]
        assert [payload["status"] for payload in _implementation_payloads(service, ref)] == [
            "WAITING",
        ]
        assert failed["floor_history"] == [] and failed["archive_count"] == 0
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _target_state(target) == INITIAL_STATE and flaky["writes"] == []
        assert _journal(target) == [("apply", f"auto-apply:{ref}", None)]
    finally:
        service.close()

    # Cold start on a fresh connection/router: recovery completes the original
    # bound request and backfills its APPLIED receipt without re-signing.
    reopened, new_router = _open(root, target)
    new_writes = _instrument(new_router)
    try:
        before_recovery = _db(reopened, ref)
        assert before_recovery["request"] == ("approved", 2, 2, "NOT_REQUIRED")
        assert before_recovery["floor_history"] == []
        detail = reopened.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["status"] == "approved"
        assert detail["allowed_actions"] == ["resume"]
        assert detail["implementation_result"]["status"] == "FAILED_OR_UNCONFIRMED"
        assert detail["pending_disposition"] == "AWAITING_AUTHORIZED_RESUME"
        assert list(detail["approval_floor_history"]) == []
        assert detail["risk_audit"]["history_count"] == 0
        assert detail["risk_audit"]["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT

        reopened.recover_approved()
        assert new_writes == [applied_state]
        assert _target_state(target) == applied_state
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        recovered = _db(reopened, ref)
        assert recovered["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
        assert recovered["approvals"] == [
            ("reviewer_a", "first", "approved", "first valid sign"),
            ("reviewer_b", "second", "approved", "second valid sign"),
        ]
        assert [event[0] for event in recovered["events"]] == [
            "APPROVAL", "APPROVAL", "IMPLEMENTATION", "IMPLEMENTATION",
        ]
        payloads = _implementation_payloads(reopened, ref)
        assert [payload["status"] for payload in payloads] == ["WAITING", "APPLIED"]
        assert payloads[-1]["request_id"] == f"auto-apply:{ref}"
        receipt = payloads[-1]["receipt"]
        assert receipt["status"] == "APPLIED"
        assert receipt["before_version"] != receipt["after_version"]
        assert receipt["effective_at"]
        assert recovered["floor_history"] == []
        assert recovered["archive_count"] == 0
        assert _snapshot(reopened, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert _floor_history(reopened, ref) == []

        # Repeated cold-start recovery and approval replay are no-ops: business
        # DB, snapshot, audit and target get zero new writes/rows.
        after_recovery = _db(reopened, ref)
        reopened.recover_approved()
        replay = reopened.approve_change_request(
            ref, {"note": "replay after recovered"}, _meta("reviewer_b"),
        ).body["data"]
        assert replay["status"] == "APPLIED"
        assert _db(reopened, ref) == after_recovery
        assert new_writes == [applied_state]
        assert _target_state(target) == applied_state
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        assert _floor_history(reopened, ref) == []
        audit = reopened.get_change_request(
            ref, _meta("reviewer_a"),
        ).body["data"]["risk_audit"]
        assert audit["history_count"] == 0 and audit["verified"] is True
        assert audit["original_snapshot"] == audit["current_snapshot"]
        assert audit["current_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
    finally:
        reopened.close()


def test_partial_actions_exclude_proposer_signed_actor_and_same_role_approve(
    tmp_path: Path,
) -> None:
    """allowed_actions must match what the lifecycle actually permits."""
    roster = ApprovalRoster(approvers=(
        Approver("reviewer_a", "quality"),
        Approver("reviewer_c", "quality"),
        Approver("reviewer_b", "operations"),
        Approver("EvalAgent", "automation"),
    ))
    root = tmp_path / "partial_actions"
    target = _target(root)
    service, _router = _open(root, target, roster=roster)
    try:
        ref = _seed(service, root / "evidence", [_submission()])[0]
        proposer = service.get_change_request(ref, _meta("EvalAgent")).body["data"]
        assert proposer["allowed_actions"] == []
        assert proposer["viewer"]["can_sign"] is False

        service.approve_change_request(ref, {"note": "first"}, _meta("reviewer_a"))
        signed_view = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert signed_view["allowed_actions"] == []
        assert signed_view["viewer"]["can_sign"] is False

        same_role_view = service.get_change_request(ref, _meta("reviewer_c")).body["data"]
        assert same_role_view["allowed_actions"] == ["reject"]
        assert same_role_view["viewer"]["can_sign"] is False

        other_role_view = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert other_role_view["allowed_actions"] == ["approve", "reject"]
        assert other_role_view["viewer"]["can_sign"] is True

        proposer_after = service.get_change_request(ref, _meta("EvalAgent")).body["data"]
        assert proposer_after["allowed_actions"] == []
        assert proposer_after["viewer"]["can_sign"] is False
    finally:
        service.close()


def test_self_review_and_low_privilege_identities_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "roster"
    target = _target(root)
    service, router = _open(root, target, roster=SELF_ROSTER)
    writes = _instrument(router)
    try:
        assert SELF_ROSTER.role_of("EvalAgent") == "automation"
        ref = _seed(service, root / "evidence", [_submission("PROP-ROSTER")])[0]
        before = _db(service, ref)
        attempts = (
            ("proposer in roster", "EvalAgent", _meta("EvalAgent"), 1004, 403),
            ("not in roster", "outsider", _meta("outsider"), 1004, 403),
            ("viewer role", "reviewer_a", _meta("reviewer_a", role="viewer"), 1004, 403),
            ("missing user", None, RequestMeta(role="operator"), 1003, 401),
        )
        for label, actor, meta, code, http in attempts:
            with pytest.raises(ApiError) as exc:
                service.approve_change_request(
                    ref, {"note": f"attempt: {label}"}, meta,
                )
            assert (exc.value.code, exc.value.http_status) == (code, http)
            assert _db(service, ref) == before, label
            assert _target_state(target) == INITIAL_STATE, label
            assert writes == [] and _journal(target) == [], label

        first = service.approve_change_request(
            ref, {"note": "valid first role"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        second = service.approve_change_request(
            ref, {"note": "valid second role"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert len(writes) == 1 and len(_journal(target)) == 1
    finally:
        service.close()


def test_revoke_restores_real_target_and_replay_never_writes_twice(tmp_path: Path) -> None:
    root = tmp_path / "revoke"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-REVOKE")])[0]
        applied_state = {**INITIAL_STATE, "retrieve_top_k": 20}
        service.approve_change_request(ref, {"note": "first"}, _meta("reviewer_a"))
        service.approve_change_request(ref, {"note": "second"}, _meta("reviewer_b"))
        assert _target_state(target) == applied_state
        assert writes == [applied_state] and len(_journal(target)) == 1
        before_rollback = _db(service, ref)

        for label, meta in (
            ("outsider", _meta("outsider")),
            ("viewer", _meta("reviewer_a", role="viewer")),
        ):
            with pytest.raises(ApiError) as exc:
                service.revoke_change_request(
                    ref, {"reason": f"unauthorized revoke by {label}"}, meta,
                )
            assert (exc.value.code, exc.value.http_status) == (1004, 403), label
            assert _db(service, ref) == before_rollback, label
            assert _target_state(target) == applied_state, label
            assert len(writes) == 1 and len(_journal(target)) == 1, label

        first = service.revoke_change_request(
            ref, {"reason": "restore previous retrieval configuration"}, _meta("reviewer_b"),
        ).body["data"]
        assert first["status"] == "SUCCEEDED" and first["replayed"] is False
        assert first["retest_state"] == "NOT_CONFIGURED"
        assert first["retest"] is None and first["retest_error"] is None
        assert first["run_code"].startswith("config-")
        assert _target_state(target) == INITIAL_STATE
        assert writes == [applied_state, INITIAL_STATE]
        rows = _journal(target)
        assert rows == [
            ("apply", f"auto-apply:{ref}", "APPLIED"),
            ("rollback", f"revoke:{ref}", "SUCCEEDED"),
        ]
        db = _db(service, ref)
        assert db["request"] == ("APPLIED", 2, 2, "ROLLED_BACK")
        assert [event[0] for event in db["events"]] == [
            "APPROVAL", "APPROVAL", "IMPLEMENTATION", "IMPLEMENTATION",
            "ROLLBACK", "ROLLBACK",
        ]
        record = service._formal_store.get(ref)
        assert record is not None and record.rollback_status is RollbackStatus.SUCCEEDED
        detail = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert detail["rollback_status"] == "ROLLED_BACK"
        assert detail["rollback_result"]["status"] == "ROLLED_BACK"
        rollback_receipts = detail["rollback_result"]["receipts"]
        assert len(rollback_receipts) == 1
        assert rollback_receipts[0]["receipt_ref"] == first["run_code"]
        assert rollback_receipts[0]["receipt_status"] == "SUCCEEDED"
        assert "revoke" not in detail["allowed_actions"]

        events_before_replay = db["events"]
        replay = service.revoke_change_request(
            ref, {"reason": "replayed after success"}, _meta("reviewer_b"),
        ).body["data"]
        assert replay["status"] == "SUCCEEDED" and replay["replayed"] is True
        assert replay["run_code"] == first["run_code"]
        assert replay["retest_state"] == "NOT_CONFIGURED" and replay["retest"] is None
        assert _target_state(target) == INITIAL_STATE
        assert writes == [applied_state, INITIAL_STATE]
        assert len(_journal(target)) == 2
        assert _db(service, ref)["events"] == events_before_replay

        with pytest.raises(ApiError) as exc:
            service.revoke_change_request(
                ref, {"reason": "another operator replay"}, _meta("reviewer_a"),
            )
        assert (exc.value.code, exc.value.http_status) == (3001, 409)
        assert _target_state(target) == INITIAL_STATE
        assert writes == [applied_state, INITIAL_STATE]
        assert len(_journal(target)) == 2
        assert _db(service, ref)["events"] == events_before_replay
    finally:
        service.close()


def test_restart_after_apply_replays_approve_and_revoke_without_duplicate_writes(tmp_path: Path) -> None:
    root = tmp_path / "restart_apply"
    target = _target(root)
    applied_state = {**INITIAL_STATE, "retrieve_top_k": 20}
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-RESTART-A")])[0]
        service.approve_change_request(ref, {"note": "first"}, _meta("reviewer_a"))
        service.approve_change_request(ref, {"note": "second"}, _meta("reviewer_b"))
        assert _target_state(target) == applied_state
        assert writes == [applied_state] and len(_journal(target)) == 1
        events = _db(service, ref)["events"]
    finally:
        service.close()

    reopened, new_router = _open(root, target)
    new_writes = _instrument(new_router)
    try:
        reopened.recover_approved()
        assert new_writes == [] and _target_state(target) == applied_state
        assert _db(reopened, ref)["events"] == events

        approve_replay = reopened.approve_change_request(
            ref, {"note": "approve replay after restart"}, _meta("reviewer_b"),
        ).body["data"]
        assert approve_replay["status"] == "APPLIED"
        assert _db(reopened, ref)["events"] == events
        assert _target_state(target) == applied_state
        assert new_writes == [] and len(_journal(target)) == 1
        detail = reopened.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["implementation_result"]["status"] == "APPLIED"
        assert len(detail["implementation_result"]["receipts"]) == 1
        assert detail["allowed_actions"] == ["revoke"]

        rollback = reopened.revoke_change_request(
            ref, {"reason": "restore after restart"}, _meta("reviewer_b"),
        ).body["data"]
        assert rollback["status"] == "SUCCEEDED" and rollback["replayed"] is False
        assert _target_state(target) == INITIAL_STATE
        assert new_writes == [INITIAL_STATE]
        assert _journal(target) == [
            ("apply", f"auto-apply:{ref}", "APPLIED"),
            ("rollback", f"revoke:{ref}", "SUCCEEDED"),
        ]
        events_after_revoke = _db(reopened, ref)["events"]
        assert len(events_after_revoke) == 6

        rollback_replay = reopened.revoke_change_request(
            ref, {"reason": "revoke replay after restart"}, _meta("reviewer_b"),
        ).body["data"]
        assert rollback_replay["status"] == "SUCCEEDED" and rollback_replay["replayed"] is True
        assert rollback_replay["run_code"] == rollback["run_code"]
        assert _target_state(target) == INITIAL_STATE
        assert new_writes == [INITIAL_STATE] and len(_journal(target)) == 2
        assert _db(reopened, ref)["events"] == events_after_revoke
    finally:
        reopened.close()


def test_restart_after_revoke_keeps_rollback_closed_and_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "restart_revoked"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-RESTART-B")])[0]
        service.approve_change_request(ref, {"note": "first"}, _meta("reviewer_a"))
        service.approve_change_request(ref, {"note": "second"}, _meta("reviewer_b"))
        revoke = service.revoke_change_request(
            ref, {"reason": "rollback before restart"}, _meta("reviewer_b"),
        ).body["data"]
        assert revoke["status"] == "SUCCEEDED" and revoke["replayed"] is False
        assert _target_state(target) == INITIAL_STATE
        assert len(writes) == 2 and len(_journal(target)) == 2
        events = _db(service, ref)["events"]
        request_row = _db(service, ref)["request"]
    finally:
        service.close()

    reopened, new_router = _open(root, target)
    new_writes = _instrument(new_router)
    try:
        reopened.recover_approved()
        assert new_writes == [] and _target_state(target) == INITIAL_STATE
        assert _db(reopened, ref)["events"] == events

        approve_replay = reopened.approve_change_request(
            ref, {"note": "approve replay after rollback"}, _meta("reviewer_a"),
        ).body["data"]
        assert approve_replay["status"] == "APPLIED"
        assert _db(reopened, ref)["events"] == events
        assert _db(reopened, ref)["request"] == request_row
        assert new_writes == [] and len(_journal(target)) == 2

        revoke_replay = reopened.revoke_change_request(
            ref, {"reason": "revoke replay after restart"}, _meta("reviewer_b"),
        ).body["data"]
        assert revoke_replay["status"] == "SUCCEEDED" and revoke_replay["replayed"] is True
        assert revoke_replay["run_code"] == revoke["run_code"]
        assert _target_state(target) == INITIAL_STATE
        assert new_writes == [] and len(_journal(target)) == 2
        assert _db(reopened, ref)["events"] == events
        detail = reopened.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert detail["rollback_status"] == "ROLLED_BACK"
        assert detail["rollback_result"]["status"] == "ROLLED_BACK"
        assert len(detail["rollback_result"]["receipts"]) == 1
        assert detail["implementation_result"]["status"] == "APPLIED"
    finally:
        reopened.close()


def test_required_approvals_match_effective_risk_and_gate_high_risk(tmp_path: Path) -> None:
    # 1) Explicitly HIGH retrieval_config -> effective HIGH -> 2 approvals, first sign never writes.
    root = tmp_path / "declared_high"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        proposal = _submission("PROP-RISK-HIGH")
        evaluation = evaluate(proposal.proposal)
        assert evaluation.declared is RiskLevel.HIGH
        assert evaluation.effective is RiskLevel.HIGH
        assert evaluation.required_signatures == 2
        ref = _seed(service, root / "evidence", [proposal])[0]
        record = service._formal_store.get(ref)
        assert record is not None and record.risk_snapshot is not None
        snapshot = record.risk_snapshot
        assert snapshot["declared"] == "HIGH" and snapshot["effective"] == "HIGH"
        assert int(snapshot["required_signatures"]) == 2
        row = service.connection.execute(
            "SELECT risk_level, required_approvals FROM change_request WHERE chg_code = ?",
            (ref,),
        ).fetchone()
        assert tuple(row) == ("high", 2)
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["review_requirement"]["required_count"] == 2
        assert detail["review_requirement"]["completed_count"] == 0
        assert "两名不同角色" in detail["review_requirement"]["description"]
        first = service.approve_change_request(
            ref, {"note": "first high-risk signature"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert first["current_approvals"] == 1
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        second = service.approve_change_request(
            ref, {"note": "second high-risk signature"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert len(writes) == 1
    finally:
        service.close()

    # 2) Declared LOW but a high-risk target component -> effective HIGH -> still 2 signatures.
    root = tmp_path / "effective_high"
    target = _target(root)
    # Effective-HIGH comes from the controlled retrieval component itself;
    # wiki_zh.security was a pre-T3 synthetic alias and is intentionally not a
    # controlled retrieval target in the capability allowlist.
    service, router = _open(root, target, target_id="wiki_zh")
    writes = _instrument(router)
    try:
        proposal = _submission(
            "PROP-RISK-EFFECTIVE", risk=RiskLevel.LOW, target_id="wiki_zh",
        )
        evaluation = evaluate(proposal.proposal)
        assert evaluation.declared is RiskLevel.LOW
        assert evaluation.effective is RiskLevel.HIGH
        assert evaluation.required_signatures == 2
        ref = _seed(service, root / "evidence", [proposal])[0]
        row = service.connection.execute(
            "SELECT risk_level, required_approvals FROM change_request WHERE chg_code = ?",
            (ref,),
        ).fetchone()
        assert tuple(row) == ("high", 2)
        record = service._formal_store.get(ref)
        assert record is not None and record.risk_snapshot is not None
        assert record.risk_snapshot["effective"] == "HIGH"
        assert int(record.risk_snapshot["required_signatures"]) == 2
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["execution_capability"]["supported"] is True
        first = service.approve_change_request(
            ref, {"note": "first effective-high signature"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        second = service.approve_change_request(
            ref, {"note": "second effective-high signature"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert len(writes) == 1
    finally:
        service.close()

    # 3) Declared LOW retrieve_top_k -> D-1 裁决 retrieval_config 整体判 HIGH -> 2 signatures.
    root = tmp_path / "effective_high_retrieval"
    target = _target(root)
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        proposal = _submission("PROP-RISK-LOW", risk=RiskLevel.LOW)
        evaluation = evaluate(proposal.proposal)
        assert evaluation.declared is RiskLevel.LOW
        assert evaluation.effective is RiskLevel.HIGH
        assert evaluation.required_signatures == 2
        ref = _seed(service, root / "evidence", [proposal])[0]
        row = service.connection.execute(
            "SELECT risk_level, required_approvals FROM change_request WHERE chg_code = ?",
            (ref,),
        ).fetchone()
        assert tuple(row) == ("high", 2)
        record = service._formal_store.get(ref)
        assert record is not None and record.risk_snapshot is not None
        assert record.risk_snapshot["effective"] == "HIGH"
        assert int(record.risk_snapshot["required_signatures"]) == 2
        first = service.approve_change_request(
            ref, {"note": "first retrieval-high signature"}, _meta("reviewer_a"),
        ).body["data"]
        assert first["status"] == "partially_approved"
        assert _target_state(target) == INITIAL_STATE
        assert writes == [] and _journal(target) == []
        second = service.approve_change_request(
            ref, {"note": "second retrieval-high signature"}, _meta("reviewer_b"),
        ).body["data"]
        assert second["status"] == "APPLIED"
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert len(writes) == 1
    finally:
        service.close()


def test_get_change_request_capability_actions_and_implementation_are_not_forged(tmp_path: Path) -> None:
    root = tmp_path / "capability"
    target = _target(root)

    # A) Labelled retrieval_config but the deployment has no retrieval executor.
    service, _router = _open(root, target, retrieval=False)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-CAPABILITY")])[0]
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        capability = detail["execution_capability"]
        assert capability["supported"] is False
        assert "EXECUTOR_NOT_REGISTERED" in capability["codes"]
        assert capability["registered_components"] == []
        assert detail["allowed_actions"] == []
        assert detail["signing_preflight"]["supported"] is False
        assert detail["implementation_result"]["status"] == "NOT_IMPLEMENTED"
        assert detail["implementation_result"]["receipts"] == []
        assert detail["viewer"]["approval_role"] == "quality"

        with pytest.raises(ApiError) as exc:
            service.approve_change_request(
                ref, {"note": "must not sign without executor"}, _meta("reviewer_a"),
            )
        assert (exc.value.code, exc.value.http_status) == (3001, 409)
        assert exc.value.data["execution_capability"]["supported"] is False
        db = _db(service, ref)
        assert db["request"] == ("pending", 0, 2, "NOT_REQUIRED")
        assert db["approvals"] == [] and db["events"] == []
        assert _target_state(target) == INITIAL_STATE and _journal(target) == []
        blocked = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert blocked["allowed_actions"] == []
        assert blocked["implementation_result"]["status"] == "NOT_IMPLEMENTED"
        assert [item["event_type"] for item in blocked["recovery_issues"]] == ["PRE_SIGN_BLOCKED"]
        assert blocked["recovery_issues"][0]["state"] == "UNSIGNED_PREFLIGHT_BLOCKED"
    finally:
        service.close()

    # B) Same DB reopened with the controlled retrieval executor: actions follow real capability/roster.
    service, router = _open(root, target)
    writes = _instrument(router)
    try:
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["execution_capability"]["supported"] is True
        assert detail["allowed_actions"] == ["approve", "reject"]
        assert detail["signed_by_viewer"] is False
        assert detail["viewer"]["approval_role"] == "quality"
        assert detail["viewer"]["can_sign"] is True
        outsider = service.get_change_request(ref, _meta("outsider")).body["data"]
        assert outsider["allowed_actions"] == []
        assert outsider["viewer"]["approval_role"] is None
        assert outsider["viewer"]["can_sign"] is False
        assert outsider["viewer"]["role"] == "readonly"
        viewer_user = service.get_change_request(ref, _meta("viewer_user", role="viewer")).body["data"]
        assert viewer_user["allowed_actions"] == []
        assert viewer_user["viewer"]["can_sign"] is False
        assert detail["implementation_result"]["status"] == "NOT_IMPLEMENTED"

        service.approve_change_request(ref, {"note": "first capability-aware signature"}, _meta("reviewer_a"))
        partial_a = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert partial_a["allowed_actions"] == []
        assert partial_a["signed_by_viewer"] is True
        assert partial_a["implementation_result"]["status"] == "NOT_IMPLEMENTED"
        assert partial_a["implementation_result"]["receipts"] == []
        partial_b = service.get_change_request(ref, _meta("reviewer_b")).body["data"]
        assert partial_b["allowed_actions"] == ["approve", "reject"]
        assert service.get_change_request(ref, _meta("outsider")).body["data"]["allowed_actions"] == []
        assert _target_state(target) == INITIAL_STATE and writes == [] and _journal(target) == []

        service.approve_change_request(ref, {"note": "second capability-aware signature"}, _meta("reviewer_b"))
        applied = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert applied["status"] == "APPLIED"
        assert applied["allowed_actions"] == ["revoke"]
        assert applied["execution_capability"]["supported"] is True
        impl = applied["implementation_result"]
        assert impl["status"] == "APPLIED" and len(impl["receipts"]) == 1
        assert impl["receipts"][0]["receipt_status"] == "APPLIED"
        assert service.get_change_request(ref, _meta("outsider")).body["data"]["allowed_actions"] == []
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert writes == [{**INITIAL_STATE, "retrieve_top_k": 20}]
    finally:
        service.close()

    # C) approved but the target write fails: never APPLIED until a real receipt exists.
    root = tmp_path / "failed_apply"
    target = _target(root)
    service, router = _open(root, target)
    flaky = _flaky(router)
    try:
        ref = _seed(service, root / "evidence", [_submission("PROP-APPLY-FAIL")])[0]
        service.approve_change_request(ref, {"note": "first approval"}, _meta("reviewer_a"))
        with pytest.raises(ApiError) as exc:
            service.approve_change_request(ref, {"note": "second approval"}, _meta("reviewer_b"))
        assert (exc.value.code, exc.value.http_status) == (3001, 409)
        assert exc.value.data["incident"]["state"] == "APPROVED_NOT_CONFIRMED_APPLIED"
        assert _target_state(target) == INITIAL_STATE and flaky["writes"] == []
        assert _journal(target) == [("apply", f"auto-apply:{ref}", None)]
        db = _db(service, ref)
        assert db["request"] == ("approved", 2, 2, "NOT_REQUIRED")
        assert [(event[0], event[2], event[3]) for event in db["events"]] == [
            ("APPROVAL", "pending", "partially_approved"),
            ("APPROVAL", "partially_approved", "approved"),
            ("IMPLEMENTATION", "approved", "approved"),
        ]
        # The valid 2/2 order and failed apply must not append floor history or
        # rewrite its current-policy snapshot.
        assert db["floor_history"] == [] and db["archive_count"] == 0
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        detail = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert detail["status"] == "approved"
        assert detail["allowed_actions"] == ["resume"]
        assert detail["execution_capability"]["supported"] is True
        assert list(detail["approval_floor_history"]) == []
        assert detail["risk_audit"]["history_count"] == 0
        assert detail["risk_audit"]["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        impl = detail["implementation_result"]
        assert impl["status"] == "FAILED_OR_UNCONFIRMED"
        assert impl["receipts"] == []
        assert detail["pending_disposition"] == "AWAITING_AUTHORIZED_RESUME"
        assert detail["recovery_issues"][0]["event_type"] == "IMPLEMENTATION_BLOCKED"
        assert detail["recovery_issues"][0]["state"] == "APPROVED_NOT_CONFIRMED_APPLIED"
        assert [
            (item["event_type"], item["outcome"], item["receipt_status"])
            for item in detail["timeline"]
        ] == [
            ("APPROVAL", "APPROVE", None),
            ("APPROVAL", "APPROVE", None),
            ("IMPLEMENTATION", "WAITING", None),
        ]

        flaky["fail"] = False
        resumed = service.resume_change_request(ref, {}, _meta("reviewer_a")).body["data"]
        assert resumed["status"] == "APPLIED"
        after = service.get_change_request(ref, _meta("reviewer_a")).body["data"]
        assert after["implementation_result"]["status"] == "APPLIED"
        assert len(after["implementation_result"]["receipts"]) == 1
        assert _target_state(target) == {**INITIAL_STATE, "retrieve_top_k": 20}
        assert flaky["writes"] == [{**INITIAL_STATE, "retrieve_top_k": 20}]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
        resumed_db = _db(service, ref)
        assert resumed_db["request"] == ("APPLIED", 2, 2, "NOT_REQUIRED")
        assert resumed_db["approvals"] == [
            ("reviewer_a", "first", "approved", "first approval"),
            ("reviewer_b", "second", "approved", "second approval"),
        ]
        assert resumed_db["floor_history"] == [] and resumed_db["archive_count"] == 0
        assert _snapshot(service, ref) == _CURRENT_RETRIEVAL_SNAPSHOT
        assert list(after["approval_floor_history"]) == []
        assert after["risk_audit"]["history_count"] == 0
        assert after["risk_audit"]["original_snapshot"] == _CURRENT_RETRIEVAL_SNAPSHOT
        # Approval replay after the recovered APPLIED state is read-only.
        replay = service.approve_change_request(
            ref, {"note": "replay after receipt backfill"}, _meta("reviewer_b"),
        ).body["data"]
        assert replay["status"] == "APPLIED"
        assert _db(service, ref) == resumed_db
        assert flaky["writes"] == [{**INITIAL_STATE, "retrieve_top_k": 20}]
        assert _journal(target) == [("apply", f"auto-apply:{ref}", "APPLIED")]
    finally:
        service.close()
