"""Formal local management deployment entry (isolated test accounts, no demo seed).

Environment is explicit: --db points to a prepared handoff SQLite database,
--accounts points to a JSON list of service-side accounts, and either
--calibration or --redteam-dir selects a real change executor.  No demo
proposal is seeded and no X-Demo-User/header role is trusted.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi import Request, Response  # noqa: E402
from openkb_eval.evolve.rollback_retest import build_retest_coordinator  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
import uvicorn  # noqa: E402

from openkb_eval import __version__  # noqa: E402
from openkb_eval.agent_core.agent_settings import Approver  # noqa: E402
from openkb_eval.agent_core.models import ProposalStatus, RiskLevel, change_component  # noqa: E402
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.change_executor_router import build_change_executor_router  # noqa: E402
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore  # noqa: E402
from openkb_eval.evolve.management.api_app import create_management_app  # noqa: E402
from openkb_eval.evolve.management.service import ManagementService, run_shared_diagnostics  # noqa: E402
from openkb_eval.evolve.proposal_lifecycle import (  # noqa: E402
    ApprovalDecision, ImplementationRequest, ProposalLifecycleService,
    ProposalLifecycleError, RollbackRequest, _rollback_events,
)
from openkb_eval.evolve.risk_policy import (  # noqa: E402
    approval_requirement,
    evaluate as evaluate_risk,
)
from openkb_eval.evolve.management.common import ApiError, require_object, success  # noqa: E402
from openkb_eval.evolve.baseline_qualification import (  # noqa: E402
    BaselineExpectation,
    qualify_report_store_baseline,
)
from openkb_eval.evolve.baseline_precheck import (  # noqa: E402
    preimplementation_baseline_lock,
    qualify_configured_baseline,
)
from openkb_eval.evolve.formal_assembly import (  # noqa: E402
    build_formal_router,
    build_live_runner,
    ensure_runtime_catalog,
    inspect_formal_capabilities,
    resolve_runtime_binding,
)
from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate  # noqa: E402
from openkb_eval.evolve.proposal_capability import assess_proposal_capability  # noqa: E402
from openkb_eval.evolve.report_store_retest import (  # noqa: E402
    build_fresh_measurement_provider,
    validate_linked_test_profile,
)
from openkb_eval.evolve.fresh_measurement import FreshMeasurementService  # noqa: E402
from openkb_eval.evolve.retest_runner_compat import probe_runner_capabilities  # noqa: E402


def load_accounts(path: Path) -> tuple[dict[str, dict[str, str]], ApprovalRoster]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not data:
        raise ValueError("accounts file must be a non-empty JSON list")
    accounts: dict[str, dict[str, str]] = {}
    approvers: list[Approver] = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("invalid account entry")
        username = str(item.get("username", "")).strip()
        password = str(item.get("password", ""))
        role = str(item.get("role", "")).strip()
        if not username or not password or not role or username in accounts:
            raise ValueError("account needs unique username, password and role")
        accounts[username] = {"password": password, "role": role}
        if item.get("approver") is True:
            approvers.append(Approver(name=username, role=role))
    roster = ApprovalRoster(approvers=tuple(approvers))
    roster.validate()
    return accounts, roster


def _ensure_calibration(path: Path) -> None:
    """幂等初始化裁判校准状态文件（对齐 serve_agent 开箱行为）。"""
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    path.write_text(json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _ensure_retrieval_config(path: Path) -> None:
    """幂等初始化检索配置目标文件（对齐 serve_agent 开箱行为）。"""
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "multi_hop_mode": "single_shot",
        "per_doc_dedup": False,
        "query_decomposition": False,
        "rerank_enabled": False,
        "retrieve_top_k": 5,
    }
    path.write_text(json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def make_identity(
    accounts: dict[str, dict[str, str]], sessions: dict[str, tuple[str, float]] | None = None,
    roster: ApprovalRoster | None = None,
):
    def protocol_role(username: str) -> str:
        if roster is not None and roster.role_of(username) is None:
            return "viewer"
        return "operator"

    def identity(request: Request) -> tuple[str, str] | None:
        token = None
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header.split(" ", 1)[1].strip()
        if not token:
            token = request.cookies.get("evalagent_session")
        if token and sessions is not None:
            entry = sessions.get(token)
            if entry is not None and entry[1] > time.time():
                return entry[0], protocol_role(entry[0])
            sessions.pop(token, None)
            return None
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("basic "):
            return None
        try:
            raw = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
            username, password = raw.split(":", 1)
        except Exception:
            return None
        account = accounts.get(username)
        if account is None or not hmac.compare_digest(account["password"], password):
            return None
        return username, protocol_role(username)
    return identity


def verify_password(accounts: dict[str, dict[str, str]], username: str, password: str) -> dict[str, str] | None:
    account = accounts.get(username)
    if account is None or not hmac.compare_digest(account["password"], password):
        return None
    return account


class FormalManagementService(ManagementService):
    """ManagementService with same-file handoff read and post-signature apply."""

    def __init__(self, database: str | Path, *, roster: ApprovalRoster, router: Any,
                 retest_coordinator: Any = None, **kwargs: Any):
        self._formal_roster = roster
        self._formal_router = router
        self._retest_coordinator = retest_coordinator
        super().__init__(database, approval_roster=roster, **kwargs)
        self._formal_store = FormalProposalStore(self._connection, payload_root=self._evidence_dir)
        self._formal_lifecycle = ProposalLifecycleService(
            self._formal_store, approval_role=roster.role_of,
            authorize_executor=lambda actor, _source: actor == "executor",
            authorize_rollback=lambda actor, _source, _receipt: roster.role_of(actor) is not None,
            authorize_rollback_request=lambda request, _source: roster.role_of(request.executor_id) is not None,
            lookup_receipt=router.lookup_implementation,
        )

    def _record_recovery_issue(
        self, code: str, reason: str, phase: str = "IMPLEMENTATION_RECOVERY", *,
        request_id: str | None = None, state: str | None = None,
        allowed_actions: list[str] | None = None,
    ) -> dict[str, Any]:
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS handoff_recovery_audit ("
            "audit_id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_ref TEXT NOT NULL, "
            "event_type TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        columns = {
            str(row[1]) for row in self._connection.execute("PRAGMA table_info(handoff_recovery_audit)")
        }
        for name, sql_type in (
            ("request_id", "TEXT"), ("state", "TEXT"), ("allowed_actions_json", "TEXT"),
        ):
            if name not in columns:
                self._connection.execute(f"ALTER TABLE handoff_recovery_audit ADD COLUMN {name} {sql_type}")
        cursor = self._connection.execute(
            "INSERT INTO handoff_recovery_audit "
            "(proposal_ref, event_type, reason, created_at, request_id, state, allowed_actions_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (code, phase, reason[:1000], now, request_id, state,
             json.dumps(allowed_actions or [], ensure_ascii=False)),
        )
        incident_id = int(cursor.lastrowid)
        self._connection.commit()
        return {
            "incident_id": incident_id, "proposal_ref": code, "request_id": request_id,
            "event_type": phase, "state": state or "BLOCKED", "reason": reason[:1000],
            "created_at": now, "allowed_actions": allowed_actions or [],
            "resolution_entry": (
                "停止写入并核对原运行目录；由授权管理员离线执行 "
                "release/control.py repair-snapshot --runtime <runtime> "
                f"--proposal-ref <proposal_ref> --request-id {request_id or '<apply-request>'} "
                "--snapshot-file <经摘要核验的可信原件> --operator <name> --reason <reason>"
            ),
        }

    @staticmethod
    def _reason(exc: Exception) -> str:
        if isinstance(exc, ProposalLifecycleError):
            return f"{type(exc).__name__}[{exc.error_code}]: {exc}"
        return f"{type(exc).__name__}: {exc}"

    def _validate_recovery_evidence(self, code: str, source: Any) -> None:
        draft = self._connection.execute(
            "SELECT loop_id, evidence_codes_json FROM handoff_proposal_draft WHERE proposal_ref = ?",
            (code,),
        ).fetchone()
        if draft is None:
            raise ProposalLifecycleError("RECOVERY_EVIDENCE_INVALID", "提案缺少证据映射")
        if getattr(self._formal_store, "_payload_root", None) is None:
            self._formal_store._payload_root = Path(self._evidence_dir).resolve()
        self._formal_store._validate_draft_evidence(
            self._connection, loop_id=draft[0], evidence_codes_json=draft[1], submission=source,
        )

    def _record_baseline_precheck(self, code: str, report: dict[str, Any]) -> None:
        """Persist the pre-implementation baseline lock/qualification audit."""
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS handoff_baseline_precheck ("
            "proposal_ref TEXT PRIMARY KEY, report_json TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        now = datetime.now(timezone.utc).isoformat()
        self._connection.execute(
            "INSERT INTO handoff_baseline_precheck(proposal_ref, report_json, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT(proposal_ref) DO UPDATE SET "
            "report_json = excluded.report_json, created_at = excluded.created_at",
            (code, json.dumps(report, ensure_ascii=False, sort_keys=True), now),
        )
        self._connection.commit()

    def _get_baseline_precheck(self, code: str) -> dict[str, Any] | None:
        table = self._connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoff_baseline_precheck'"
        ).fetchone()
        if table is None:
            return None
        row = self._connection.execute(
            "SELECT report_json, created_at FROM handoff_baseline_precheck WHERE proposal_ref = ?",
            (code,),
        ).fetchone()
        if row is None:
            return None
        try:
            report = json.loads(row[0])
        except (TypeError, ValueError):
            report = {"qualified": False, "reasons": ["BASELINE_AUDIT_CORRUPT"]}
        return {"created_at": row[1], "report": report}

    def _target_restore_readback(self, code: str, receipt: Any) -> dict[str, Any] | None:
        """Read the actual controlled target after rollback and compare its digest."""
        current_version = getattr(self._formal_router, "current_version", None)
        if not callable(current_version):
            return None
        record = self._formal_store.get(code)
        if record is None:
            return None
        source = record.submission
        request = ImplementationRequest(
            code, f"readback:{code}", "executor", source.target_id,
            change_component(source.proposal.proposal_type), source.is_mock,
        )
        try:
            observed = current_version(request)
        except Exception as exc:  # noqa: BLE001 - readback failure must be visible
            restored = receipt.get("after_version") if isinstance(receipt, dict) else getattr(receipt, "after_version", None)
            return {
                "available": True, "matches": False,
                "restored_version": restored,
                "observed_version": None,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            }
        restored = receipt.get("after_version") if isinstance(receipt, dict) else getattr(receipt, "after_version", None)
        return {
            "available": True, "matches": bool(observed == restored),
            "restored_version": restored, "observed_version": observed,
            "target_component": request.target_component,
        }

    def _assert_approved_fact(self, code: str, record: Any) -> None:
        """Recheck persisted approval facts before backfill or execution."""
        row = self._connection.execute(
            "SELECT status,current_approvals,required_approvals FROM change_request "
            "WHERE chg_code=?", (code,),
        ).fetchone()
        approvals = [
            event for event in record.later_events
            if event.event_type == "APPROVAL" and event.detail
            and event.detail.get("decision") == "APPROVE"
        ]
        actors = {event.actor for event in approvals}
        roles = {str((event.detail or {}).get("role")) for event in approvals}
        if row is None:
            raise ProposalLifecycleError("APPROVAL_FACT_INVALID", "已批准原单缺少正式审批主记录")
        stored_status, stored_count, required = row[0], int(row[1]), int(row[2])
        # Policy upgrades (for example D-1 for retrieval_config) can raise the
        # current threshold above the value frozen when an old order was
        # queued.  Never auto-apply or resume an old APPROVED/1/1 order merely
        # because its historical row said one signature was enough.
        required = max(
            required,
            approval_requirement(
                record.submission.proposal, snapshot=record.risk_snapshot, floor=1,
            ),
        )
        if (
            stored_status != "approved" or required < 1
            or stored_count != len(approvals) or len(actors) < required
            or (required >= 2 and len(roles) < required)
        ):
            raise ProposalLifecycleError(
                "APPROVAL_FACT_INVALID",
                f"审批人数、角色或正式状态不一致（需要 {required} 个不同审批人/角色，"
                f"当前记录 {stored_count} 人、{len(actors)} 个审批人、{len(roles)} 个角色），"
                "不能补录或实施；策略升级前的在途提案应补足签署或重新发起审批",
            )

    def _signature_preflight(self, code: str, record: Any) -> dict[str, Any]:
        """Full capability + payload + current-version + evidence validation for a new signature."""
        structural = assess_proposal_capability(
            self._formal_router, record.submission, validate_change=False,
        )
        if not structural["supported"]:
            return structural
        result = assess_proposal_capability(
            self._formal_router, record.submission, validate_change=True,
        )
        if result["supported"]:
            try:
                self._validate_recovery_evidence(code, record.submission)
            except Exception as exc:
                result = {**result, "supported": False}
                result["codes"] = [*result["codes"], "EVIDENCE_INVALID"]
                result["reasons"] = [
                    *result["reasons"],
                    f"EVIDENCE_INVALID: 证据映射或受控原件核验失败：{type(exc).__name__}: {exc}",
                ]
                result["validated_current_target"] = False
        return result

    def _apply_after_signature(self, code: str) -> None:
        """Backfill or apply one approved order under its stable original request.

        A read-only executor lookup precedes any current-target validation: an
        old host may already have written v2 while its main DB only says
        APPROVED.  A matching trusted receipt is validated and backfilled under
        the original request without touching the target.  Without a receipt,
        the persisted intent, evidence and executor validation guard the only
        possible first write.
        """
        record = self._formal_store.get(code)
        if record is None or record.status is not ProposalStatus.APPROVED:
            return
        self._assert_approved_fact(code, record)
        capability = assess_proposal_capability(
            self._formal_router, record.submission, validate_change=False,
        )
        if not capability["supported"]:
            raise ProposalLifecycleError(
                "PROPOSAL_CAPABILITY_UNAVAILABLE", "；".join(capability["reasons"]),
            )
        request_id = f"auto-apply:{code}"
        source = record.submission
        request = ImplementationRequest(
            code, request_id, "executor", source.target_id,
            change_component(source.proposal.proposal_type), source.is_mock,
        )
        existing_events = [
            event for event in record.later_events
            if event.event_type == "IMPLEMENTATION" and event.detail
            and event.detail.get("request_id") == request_id
        ]
        if any(
            (event.detail or {}).get("status") in ("APPLIED", "FAILED")
            for event in existing_events
        ):
            raise ProposalLifecycleError(
                "RECOVERY_MAIN_STATE_INCONSISTENT",
                "主库已有原请求终态实施事件但单据仍为 approved，需人工核验",
            )
        receipt = self._formal_router.lookup_implementation(request)
        if receipt is not None:
            # No main-table write before every identity/binding/version/payload
            # check has passed.  In particular never compare historical v2
            # against the proposal's original v1 as if it were fresh drift.
            validator = getattr(self._formal_router, "validate_recorded_implementation", None)
            if not callable(validator):
                raise ProposalLifecycleError(
                    "RECOVERY_PAYLOAD_VALIDATOR_MISSING",
                    "当前执行器不支持历史回执与原提案的只读核对",
                )
            validator(request, source, receipt)
            approved_at = next((
                event.occurred_at for event in record.history
                if event.event_type == "APPROVAL"
                and event.resulting_status == ProposalStatus.APPROVED.value
            ), None)
            if approved_at is None or receipt.effective_at is None:
                raise ProposalLifecycleError(
                    "RECOVERY_RECEIPT_EFFECTIVE_TIME_INVALID", "历史回执缺少原批准生效时间依据",
                )
            if not approved_at <= receipt.effective_at <= datetime.now(timezone.utc):
                raise ProposalLifecycleError(
                    "RECOVERY_RECEIPT_EFFECTIVE_TIME_INVALID",
                    "历史回执生效时间不在原批准之后或晚于当前时间，需人工核验",
                )
            try:
                self._validate_recovery_evidence(code, source)
            except Exception as exc:
                raise ProposalLifecycleError(
                    "RECOVERY_EVIDENCE_INVALID",
                    f"历史回执补录前证据无法核验：{type(exc).__name__}: {exc}",
                ) from exc
            registered = self._formal_lifecycle.register_implementation_request(
                code, actor_id="executor", request_id=request_id,
            )
            self._connection.commit()
            # Preserve the original request identity and record only the
            # verified APPLIED observation through the normal idempotent path.
            self._formal_lifecycle.refresh_implementation(
                code, actor_id="executor", request_id=request_id,
            )
            self._connection.commit()
            return

        # Pre-implementation baseline qualification and verification-plan lock.
        # This runs only on the first-write path, before any target write or
        # implementation request is registered.  A trusted receipt already
        # present is historical evidence and is handled above without re-locking.
        precheck = getattr(self, "_preimplementation_baseline_precheck", None)
        if callable(precheck) and receipt is None:
            precheck(self, code, record)
            # Freeze/plan events were committed; reload the proposal before
            # continuing so the subsequent evidence/execution checks see it.
            refreshed = self._formal_store.get(code)
            if refreshed is None:
                raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "基线锁定后无法回读原提案")
            record = refreshed

        # No trusted receipt exists.  Preserve any pre-write unfinished intent,
        # then revalidate evidence before allowing the executor's own
        # transactional validation/recovery to touch or finalize the target.
        registered = self._formal_lifecycle.register_implementation_request(
            code, actor_id="executor", request_id=request_id,
        )
        self._connection.commit()
        try:
            self._validate_recovery_evidence(code, registered.record.submission)
        except Exception as exc:
            self._record_recovery_issue(
                code, f"实施恢复前证据校验失败，已阻止写入：{self._reason(exc)}",
            )
            raise ProposalLifecycleError(
                "RECOVERY_EVIDENCE_INVALID", "恢复前证据校验失败，不能执行实施",
            ) from exc
        self._formal_router.apply(request, registered.record.submission)
        self._formal_lifecycle.refresh_implementation(
            code, actor_id="executor", request_id=request_id,
        )
        self._connection.commit()

    def approve_change_request(self, identifier: str, payload: Any, meta: Any) -> Any:
        with self._lock:
            record = self._formal_store.get(identifier)
            if record is not None and record.status is ProposalStatus.APPROVED:
                # Idempotent read of an already approved proposal.  Never rerun
                # a historical target check, add a signature or pretend APPLIED.
                return super().get_change_request(identifier, meta)
            if record is not None:
                actor = self._require_actor(meta)
                already_signed = any(
                    event.event_type == "APPROVAL" and event.actor == actor
                    for event in record.later_events
                )
                authorized_new_signer = (
                    not already_signed
                    and self._formal_roster.role_of(actor) is not None
                    and record.submission.proposal.proposer != actor
                )
                if authorized_new_signer:
                    capability = self._signature_preflight(identifier, record)
                else:
                    # Let the normal lifecycle enforce duplicate/conflict,
                    # read-only and self-approval rules without a preflight
                    # result masking its authoritative response.
                    capability = None
                if capability is not None and not capability["supported"]:
                    reason = "；".join(capability["reasons"])
                    existing = sum(
                        1 for event in record.later_events
                        if event.event_type == "APPROVAL" and event.detail
                        and event.detail.get("decision") == "APPROVE"
                    )
                    self._record_recovery_issue(
                        identifier, reason, "PRE_SIGN_BLOCKED",
                        request_id=f"approve:{identifier}",
                        state=(
                            "PARTIALLY_SIGNED_PREFLIGHT_BLOCKED" if existing
                            else "UNSIGNED_PREFLIGHT_BLOCKED"
                        ),
                        allowed_actions=["inspect_target_and_evidence", "reject", "pending_disposition"],
                    )
                    raise ApiError(
                        3001, "签前校验未通过，未记录本次签署：" + capability["reasons"][0],
                        data={"execution_capability": capability}, http_status=409,
                    )
            response = super().approve_change_request(identifier, payload, meta)
            data = response.body.get("data") if hasattr(response, "body") else response.get("data")
            status = data.get("status") if isinstance(data, dict) else None
            if status == "approved":
                try:
                    self._apply_after_signature(identifier)
                except Exception as exc:
                    # Never report APPROVED as success when the executor failed.
                    # Roll back only this connection's incomplete tail; committed
                    # approval/intention remain auditable for an explicit retry or
                    # cold-start recovery.
                    self._connection.rollback()
                    incident = None
                    try:
                        incident = self._record_recovery_issue(
                            identifier, self._reason(exc), "IMPLEMENTATION_BLOCKED",
                            request_id=f"auto-apply:{identifier}", state="APPROVED_NOT_CONFIRMED_APPLIED",
                            allowed_actions=["resume_supported_proposal", "pending_disposition"],
                        )
                    except Exception:
                        self._connection.rollback()
                    raise ApiError(
                        3001, f"实施失败，未确认生效：{self._reason(exc)}",
                        data={"incident": incident} if incident else None, http_status=409,
                    ) from exc
                return super().get_change_request(identifier, meta)
            return response

    def recover_approved(self) -> None:
        """Cold-start recovery for an APPROVED proposal whose apply may have crashed.

        The stable request id and executor journal make this idempotent: if the
        target was already written and the receipt exists, lookup returns it
        and no second apply occurs; otherwise only the missing apply is run.
        """
        rows = self._connection.execute(
            "SELECT proposal_ref FROM handoff_proposal_draft ORDER BY proposal_ref"
        ).fetchall()
        for row in rows:
            record = self._formal_store.get(row[0])
            if record is not None and record.status is ProposalStatus.APPROVED:
                try:
                    self._assert_approved_fact(record.proposal_ref, record)
                except ProposalLifecycleError:
                    # Legacy APPROVED order with fewer signatures than the
                    # current policy requires.  Keep it auditable and blocked;
                    # get_change_request reports the required re-approval
                    # instead of silently mutating the target at startup.
                    continue
                capability = assess_proposal_capability(
                    self._formal_router, record.submission, validate_change=False,
                )
                if not capability["supported"]:
                    # Preserve the two original signatures/request/evidence
                    # intact.  This unsupported pending disposition is shown
                    # by get_change_request; it is not a failed retry and must
                    # not accumulate audit rows on every restart.
                    continue
                try:
                    self._apply_after_signature(record.proposal_ref)
                except Exception as exc:
                    # Leave the proposal approved and auditable; do not fake APPLIED.
                    self._connection.rollback()
                    try:
                        self._record_recovery_issue(
                            record.proposal_ref,
                            f"冷启动恢复未完成：{self._reason(exc)}",
                        )
                    except Exception:
                        self._connection.rollback()

    def resume_change_request(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Explicit, idempotent continuation for a supported approved order.

        Never signs again.  Unsupported legacy orders are refused with the same
        concrete capability reasons and retain all original signatures.
        """
        actor = self._require_actor(meta)
        require_object(payload or {})
        if self._formal_roster.role_of(actor) is None:
            raise ApiError(1004, "当前身份无权续办实施", http_status=403)
        with self._lock:
            record = self._formal_store.get(identifier)
            if record is None:
                raise ApiError(2001, "变更单不存在")
            if record.status is not ProposalStatus.APPROVED:
                raise ApiError(2021, "仅已批准且尚未确认生效的原单可以续办")
            capability = assess_proposal_capability(
                self._formal_router, record.submission, validate_change=False,
            )
            if not capability["supported"]:
                incident = self._record_recovery_issue(
                    identifier, "；".join(capability["reasons"]), "RESUME_BLOCKED_CAPABILITY",
                    request_id=f"resume:{identifier}", state="APPROVED_UNSUPPORTED_PENDING_DISPOSITION",
                    allowed_actions=["capability_preflight", "pending_disposition"],
                )
                raise ApiError(
                    3001, "原单已保留签名，但没有可执行的真实目标；未实施、未改签名、未写目标",
                    data={"execution_capability": capability, "incident": incident}, http_status=409,
                )
            try:
                self._apply_after_signature(identifier)
            except Exception as exc:
                self._connection.rollback()
                incident = self._record_recovery_issue(
                    identifier, self._reason(exc), "RESUME_FAILED",
                    request_id=f"auto-apply:{identifier}", state="APPROVED_NOT_CONFIRMED_APPLIED",
                    allowed_actions=["retry_resume", "inspect_runtime_issue"],
                )
                raise ApiError(3001, f"续办未确认生效：{self._reason(exc)}",
                               data={"incident": incident}, http_status=409) from exc
            return super().get_change_request(identifier, meta)

    def revoke_change_request(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Authorized real recovery using the already-registered rollback request."""
        actor = self._require_actor(meta)
        body = require_object(payload)
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ApiError(1002, "原因必填，且不超过 2000 字")
        reason = reason.strip()
        with self._lock:
            record = self._formal_store.get(identifier)
            if record is None:
                raise ApiError(2001, "变更单不存在")
            # Authorization must be verified before registering a rollback
            # request or touching the target.  A viewer/unlisted account must
            # never consume the stable request id or mutate the target.
            if self._formal_roster.role_of(actor) is None:
                raise ApiError(1004, "当前身份无权执行撤销", http_status=403)
            if record.status.value not in ("APPLIED", "VERIFYING", "CONFIRMED", "EXPIRED"):
                raise ApiError(2021, "当前状态不允许 revoke")
            if record.rollback_status.value in ("SUCCEEDED", "ROLLED_BACK"):
                recovery = self._formal_store.get_rollback_recovery(identifier)
                if recovery is not None:
                    # Revoke replay after recovery closure is a read of immutable
                    # history; a new explanatory reason must not collide with
                    # the original durable rollback request binding.
                    receipt_ref = next((
                        ((event.detail or {}).get("receipt") or {}).get("receipt_ref")
                        for event in reversed(record.later_events)
                        if event.event_type == "ROLLBACK" and event.detail
                    ), None) or recovery.get("rollback_ref")
                    prior_receipt = next((
                        (event.detail or {}).get("receipt")
                        for event in reversed(record.later_events)
                        if event.event_type == "ROLLBACK" and event.detail
                        and isinstance((event.detail or {}).get("receipt"), dict)
                    ), None)
                    readback = (
                        self._target_restore_readback(identifier, prior_receipt)
                        if prior_receipt is not None else None
                    )
                    if readback is not None and readback.get("matches") is False:
                        incident = self._record_recovery_issue(
                            identifier,
                            f"撤销历史已成功，但当前目标读数与恢复版本不一致：{readback}",
                            "ROLLBACK_REPLAY_TARGET_DRIFT", request_id=f"revoke:{identifier}",
                            state="ROLLED_BACK_TARGET_DRIFT",
                            allowed_actions=["inspect_runtime_issue", "restore_trusted_snapshot"],
                        )
                        raise ApiError(
                            3001, "撤销重放未确认当前目标仍为恢复版本", data={
                                "target_restore": readback, "incident": incident,
                            }, http_status=409,
                        )
                    self._reopen_event(identifier)
                    self._connection.commit()
                    return success({
                        "chg_id": identifier, "action": "revoke", "run_code": receipt_ref,
                        "status": record.rollback_status.value, "replayed": True,
                        "retest_state": "ARCHIVED",
                        "retest": {"status": "ROLLED_BACK_ARCHIVED", "task_id": recovery.get("task_id"),
                                   "cycle_id": recovery.get("cycle_id"), "archive": recovery, "replayed": True},
                        "retest_error": None,
                        "retest_error_code": None,
                        "retest_retryable": False,
                        "target_restore": readback,
                    }, message="撤销已完成（重放，原归档不变）", meta=meta)
            request_id = f"revoke:{identifier}"
            history = _rollback_events(record, request_id)
            if history:
                # A previous attempt may have been blocked by an untrusted or
                # damaged snapshot.  After controlled repair the same operator
                # retries the same durable request; the original request body
                # (including its first recorded reason) remains the binding,
                # rather than a new free-text reason creating a false conflict.
                if history[0].actor != actor:
                    raise ApiError(
                        3001, "该撤销请求已绑定其他授权操作人；请由原操作人续办或按受控流程处置",
                        http_status=409,
                    )
            else:
                registered = self._formal_lifecycle.register_rollback_request(
                    identifier, actor_id=actor, request_id=request_id,
                    authorization_ref=f"change-request:{identifier}", reason=reason,
                )
                self._connection.commit()
                record = registered.record
                history = _rollback_events(record, request_id)
            replayed = bool(
                history and ((history[-1].detail or {}).get("receipt") or {}).get("status") == "SUCCEEDED"
            )
            if replayed:
                receipt_ref = history[-1].detail["receipt"].get("receipt_ref")
            else:
                request = RollbackRequest(**history[-1].detail["request"])
                try:
                    receipt = self._formal_router.lookup_rollback(request)
                    if receipt is None:
                        receipt = self._formal_router.execute_rollback(request)
                    self._formal_lifecycle.record_rollback(
                        identifier, actor_id=actor, receipt=receipt,
                    )
                    self._connection.commit()
                    receipt_ref = receipt.receipt_ref
                except ProposalLifecycleError as exc:
                    self._connection.rollback()
                    incident = self._record_recovery_issue(
                        identifier, str(exc), "ROLLBACK_BLOCKED", request_id=request_id,
                        state="ROLLBACK_BLOCKED",
                        allowed_actions=["restore_trusted_snapshot", "inspect_runtime_issue"],
                    )
                    raise ApiError(
                        3001, f"撤销失败，未确认恢复：{exc}", data={"incident": incident},
                        http_status=409,
                    ) from exc
            current = self._formal_store.get(identifier)
            if current is None or current.rollback_status.value not in ("SUCCEEDED", "ROLLED_BACK"):
                raise ApiError(3001, "撤销未成功，请核验目标后重试", http_status=409)
            latest_receipt = (
                (history[-1].detail or {}).get("receipt")
                if history and history[-1].detail else None
            )
            readback = (
                self._target_restore_readback(identifier, latest_receipt)
                if latest_receipt is not None else None
            )
            if readback is not None and readback.get("matches") is False:
                incident = self._record_recovery_issue(
                    identifier,
                    f"撤销回执已登记，但目标恢复读数不一致：{readback}",
                    "ROLLBACK_RESTORE_READBACK_MISMATCH", request_id=request_id,
                    state="ROLLBACK_TARGET_READBACK_MISMATCH",
                    allowed_actions=["inspect_runtime_issue", "restore_trusted_snapshot"],
                )
                raise ApiError(
                    3001, "撤销未确认目标恢复读数，不进入复测", data={
                        "target_restore": readback, "incident": incident,
                    }, http_status=409,
                )
            # A previously closed event must return to observation when its
            # confirmed change is actually rolled back.  The base management
            # service does this for its revoke paths; the formal service must
            # keep the same invariant, otherwise a closed event stays closed
            # with a stale verification_run_id and a replay ack returns 200.
            self._reopen_event(identifier)
            self._connection.commit()
            retest_result: dict[str, Any] | None = None
            retest_error: str | None = None
            retest_error_code: str | None = None
            retest_retryable = False
            retest_state = "NOT_CONFIGURED"
            if self._retest_coordinator is not None:
                retest_state = "PENDING"
                try:
                    retest_result = self._retest_coordinator.after_revoke(
                        identifier, reason=reason,
                    )
                    self._connection.commit()
                    status = retest_result.get("status")
                    if status == "ROLLED_BACK_ARCHIVED":
                        retest_state = "ARCHIVED"
                    elif status == "RETEST_BLOCKED":
                        retest_state = "BLOCKED"
                        issues = retest_result.get("issues") or []
                        retest_error_code = "RETEST_OBSERVATION_NOT_COMPARABLE"
                        retest_error = "复测终态不可比（未归档）：" + ", ".join(
                            str(item) for item in issues
                        )
                        try:
                            self._record_recovery_issue(
                                identifier, retest_error, "RETEST_BLOCKED",
                                request_id=f"retest:{identifier}",
                                state="ROLLBACK_SUCCEEDED_RETEST_BLOCKED",
                                allowed_actions=[
                                    "inspect_retest_result",
                                    "reconfigure_formal_baseline",
                                    "manual_retest",
                                ],
                            )
                        except Exception:
                            self._connection.rollback()
                    else:
                        retest_state = "PENDING"
                except Exception as exc:
                    self._connection.rollback()
                    retest_error = f"{type(exc).__name__}: {exc}"
                    retest_error_code = getattr(exc, "error_code", None) or type(exc).__name__
                    retest_retryable = isinstance(exc, (TimeoutError, ConnectionError)) or (
                        retest_error_code in {
                            "METRIC_BASELINE_UNAVAILABLE", "METRIC_QUERY_UNAVAILABLE",
                            "METRIC_SUBMISSION_UNAVAILABLE",
                        }
                    )
                    retest_state = "ERROR"
                    try:
                        self._record_recovery_issue(
                            identifier, retest_error, "RETEST_INTERRUPTED",
                            request_id=f"retest:{identifier}", state="ROLLBACK_SUCCEEDED_RETEST_PENDING",
                            allowed_actions=["restart_to_resume", "manual_retest"],
                        )
                    except Exception:
                        self._connection.rollback()
            return success({"chg_id": identifier, "action": "revoke",
                            "run_code": receipt_ref, "status": current.rollback_status.value,
                            "replayed": replayed, "retest_state": retest_state,
                            "retest": retest_result, "retest_error": retest_error,
                            "retest_error_code": retest_error_code,
                            "retest_retryable": retest_retryable,
                            "target_restore": readback},
                           message="撤销已完成（重放）" if replayed else "已执行真实撤销并登记回执",
                           meta=meta)

    def retest_change_request(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Manual retry uses the exact same idempotent automatic retest path."""
        actor = self._require_actor(meta)
        body = require_object(payload)
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ApiError(1002, "原因必填，且不超过 2000 字")
        reason = reason.strip()
        with self._lock:
            record = self._formal_store.get(identifier)
            if record is None:
                raise ApiError(2001, "变更单不存在")
            if self._formal_roster.role_of(actor) is None:
                raise ApiError(1004, "当前身份无权执行复测", http_status=403)
            rollback = next((
                event for event in reversed(record.later_events)
                if event.event_type == "ROLLBACK" and event.detail
                and event.detail.get("rollback_status") in ("SUCCEEDED", "ROLLED_BACK")
            ), None)
            if rollback is None:
                raise ApiError(2043, "撤销尚未成功，不能复测")
            if self._retest_coordinator is None:
                raise ApiError(3001, "未配置真实指标复测提供器", http_status=503)
            try:
                result = self._retest_coordinator.after_revoke(identifier, reason=reason)
                self._connection.commit()
            except ProposalLifecycleError as exc:
                self._connection.rollback()
                code = getattr(exc, "error_code", None) or "RETEST_FAILED"
                retryable = code in {
                    "METRIC_BASELINE_UNAVAILABLE", "METRIC_QUERY_UNAVAILABLE",
                    "METRIC_SUBMISSION_UNAVAILABLE",
                }
                raise ApiError(
                    3001, f"复测未完成：{exc}",
                    data={"retest_error_code": code, "retest_retryable": retryable},
                    http_status=409,
                ) from exc
            except Exception as exc:
                self._connection.rollback()
                retryable = isinstance(exc, (TimeoutError, ConnectionError))
                raise ApiError(
                    3001, f"复测未完成：{type(exc).__name__}: {exc}",
                    data={
                        "retest_error_code": type(exc).__name__,
                        "retest_retryable": retryable,
                    },
                ) from exc
            if result.get("status") == "RETEST_BLOCKED":
                issues = result.get("issues") or []
                message = "复测终态不可比，未归档：" + ", ".join(str(item) for item in issues)
                try:
                    self._record_recovery_issue(
                        identifier, message, "RETEST_BLOCKED",
                        request_id=f"retest:{identifier}",
                        state="ROLLBACK_SUCCEEDED_RETEST_BLOCKED",
                        allowed_actions=[
                            "inspect_retest_result",
                            "reconfigure_formal_baseline",
                            "manual_retest",
                        ],
                    )
                except Exception:
                    self._connection.rollback()
                raise ApiError(
                    3001, message,
                    data={
                        "retest": result,
                        "retest_error_code": "RETEST_OBSERVATION_NOT_COMPARABLE",
                        "retest_retryable": False,
                    },
                    http_status=409,
                )
            return success({
                "chg_id": identifier, "action": "retest", "run_code": result.get("task_id"),
                "status": result.get("status"), "retest": result,
            }, message="复测已归档" if result.get("status") == "ROLLED_BACK_ARCHIVED" else "复测已派发",
               meta=meta)

    # -- post-apply gain observation / verdict (real, two-period) -----------

    def _gain_coordinator_or_503(self) -> Any:
        coordinator = self._retest_coordinator
        if coordinator is None or not hasattr(coordinator, "advance_gain_observation"):
            raise ApiError(
                3001,
                "尚未接入收益观察与真实复测执行器（需要配置含 gain_policy 的 retest 配置）",
                http_status=503,
            )
        return coordinator

    def _gain_operator(self, meta: Any, action: str) -> str:
        actor = self._require_actor(meta)
        if self._formal_roster.role_of(actor) is None:
            raise ApiError(1004, f"当前身份无权执行{action}", http_status=403)
        return actor

    def _gain_call(self, identifier: str, action: str, call: Any) -> dict[str, Any]:
        """Run one durable gain-verification step under the service write lock."""
        with self._lock:
            try:
                result = call()
                self._connection.commit()
            except ProposalLifecycleError as exc:
                self._connection.rollback()
                code = getattr(exc, "error_code", None) or "GAIN_VERIFICATION_FAILED"
                retryable = code in {
                    "METRIC_BASELINE_UNAVAILABLE", "METRIC_QUERY_UNAVAILABLE",
                    "METRIC_SUBMISSION_UNAVAILABLE",
                }
                raise ApiError(
                    3001, f"{action}未完成：{exc}",
                    data={"gain_error_code": code, "gain_retryable": retryable},
                    http_status=409,
                ) from exc
            except (TimeoutError, ConnectionError) as exc:
                self._connection.rollback()
                raise ApiError(
                    3001, f"{action}结果暂时未知：{type(exc).__name__}: {exc}",
                    data={"gain_error_code": type(exc).__name__, "gain_retryable": True},
                ) from exc
            except Exception as exc:
                self._connection.rollback()
                raise ApiError(
                    3001, f"{action}未完成：{type(exc).__name__}: {exc}",
                    data={"gain_error_code": type(exc).__name__, "gain_retryable": False},
                ) from exc
        return result

    def start_gain_verification(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Start a policy-locked, two-period observation after APPLIED."""
        self._gain_operator(meta, "启动收益观察")
        body = require_object(payload or {})
        reason = body.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
            raise ApiError(1002, "reason 须为不超过 2000 字的文本")
        coordinator = self._gain_coordinator_or_503()
        result = self._gain_call(
            identifier, "启动收益观察", lambda: coordinator.start_gain_observation(identifier),
        )
        return success({
            "chg_id": identifier, "action": "start_gain_verification",
            "gain_verification": result,
        }, message="收益观察已归档" if result.get("state") == "ARCHIVED" else "收益观察已启动",
           meta=meta)

    def advance_gain_observation(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Idempotent scheduler/manual tick; auto-verdicts after both periods close."""
        self._gain_operator(meta, "推进收益观察")
        require_object(payload or {})
        coordinator = self._gain_coordinator_or_503()
        result = self._gain_call(
            identifier, "推进收益观察", lambda: coordinator.advance_gain_observation(identifier),
        )
        return success({
            "chg_id": identifier, "action": "advance_gain_observation",
            "gain_verification": result,
        }, message="收益观察已归档" if result.get("state") == "ARCHIVED" else "收益观察进行中",
           meta=meta)

    def record_gain_verdict(self, identifier: str, payload: Any, meta: Any) -> Any:
        """Authorized manual verdict fallback after closed, comparable periods."""
        actor = self._gain_operator(meta, "记录收益判定")
        body = require_object(payload)
        raw_verdict = body.get("verdict")
        reason = body.get("reason")
        if not isinstance(raw_verdict, str) or not raw_verdict.strip():
            raise ApiError(1002, "verdict 必填（CONFIRMED 或 EXPIRED）")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ApiError(1002, "reason 必填，且不超过 2000 字")
        coordinator = self._gain_coordinator_or_503()
        result = self._gain_call(
            identifier, "记录收益判定",
            lambda: coordinator.record_gain_verdict(
                identifier, actor_id=actor, verdict=raw_verdict, reason=reason.strip(),
            ),
        )
        return success({
            "chg_id": identifier, "action": "record_gain_verdict",
            "gain_verification": result,
        }, message="收益判定已归档", meta=meta)

    def _retest_progress(self, record: Any, recovery: dict[str, Any] | None) -> dict[str, Any]:
        """Derive an explicit retest state from durable events/archive only."""
        if recovery is not None:
            return {
                "state": "ARCHIVED", "retryable": False,
                "task_id": recovery.get("task_id"), "cycle_id": recovery.get("cycle_id"),
                "archive": recovery, "issues": [], "request_id": recovery.get("rollback_ref"),
                "note": "恢复归档不可等同于收益确认",
            }
        rollback = next((
            event for event in reversed(record.later_events)
            if event.event_type == "ROLLBACK" and event.detail
            and event.detail.get("rollback_status") in ("SUCCEEDED", "ROLLED_BACK")
        ), None)
        if rollback is None:
            return {"state": "NOT_REQUIRED", "retryable": False, "issues": [], "note": "尚未成功撤销"}
        verification_events = [
            event for event in record.later_events
            if event.event_type == "VERIFICATION" and event.detail
            and str(event.detail.get("cycle_id") or "").startswith("rollback:")
        ]
        request_event = next((
            event for event in verification_events
            if event.detail.get("phase") == "REQUEST"
        ), None)
        task_event = next((
            event for event in reversed(verification_events)
            if event.detail.get("phase") == "TASK"
        ), None)
        observation = next((
            event for event in reversed(verification_events)
            if event.detail.get("phase") == "OBSERVATION"
        ), None)
        pending_issues = {"RESULT_PENDING", "SUBMISSION_UNKNOWN", "RESULT_QUERY_UNKNOWN"}
        if observation is not None:
            detail = observation.detail or {}
            issues = [str(item) for item in (detail.get("issues") or [])]
            batch = detail.get("batch")
            terminal = bool(
                isinstance(batch, dict) and issues
            ) or bool(
                batch is None and any(issue not in pending_issues for issue in issues)
            )
            if terminal:
                return {
                    "state": "BLOCKED", "retryable": False,
                    "task_id": (batch or {}).get("task_id") or detail.get("task_id"),
                    "cycle_id": detail.get("cycle_id"), "issues": issues,
                    "request_id": (request_event.detail if request_event else {}).get("request_id"),
                    "note": "终态不可比，未归档；同一不可恢复结果不再重复提交",
                    "error_code": "RETEST_OBSERVATION_NOT_COMPARABLE",
                }
            if not issues and isinstance(batch, dict):
                return {
                    "state": "OBSERVED", "retryable": False,
                    "task_id": batch.get("task_id"), "cycle_id": detail.get("cycle_id"),
                    "issues": [], "batch_id": batch.get("batch_id"),
                    "request_id": (request_event.detail if request_event else {}).get("request_id"),
                    "note": "已观测但尚未形成归档",
                }
            return {
                "state": "PENDING", "retryable": True,
                "task_id": (batch or {}).get("task_id") or (task_event.detail if task_event else {}).get("task_id"),
                "cycle_id": detail.get("cycle_id"), "issues": issues,
                "request_id": (request_event.detail if request_event else {}).get("request_id"),
            }
        if task_event is not None:
            return {
                "state": "PENDING", "retryable": True,
                "task_id": (task_event.detail or {}).get("task_id"),
                "cycle_id": (task_event.detail or {}).get("cycle_id"), "issues": [],
                "request_id": (request_event.detail if request_event else {}).get("request_id"),
            }
        if request_event is not None:
            return {
                "state": "PENDING", "retryable": True, "task_id": None,
                "cycle_id": (request_event.detail or {}).get("cycle_id"), "issues": [],
                "request_id": (request_event.detail or {}).get("request_id"),
            }
        return {
            "state": "NOT_CONFIGURED" if self._retest_coordinator is None else "PENDING",
            "retryable": self._retest_coordinator is not None, "issues": [],
            "note": "尚无复测请求",
        }

    def _serialized_read(method: Any) -> Any:
        """Keep the host-owned SQLite connection single-threaded per request.

        FastAPI runs synchronous routes in a thread pool; the page fetches
        several change-request details concurrently.  The base service guards
        its own reads with ``self._lock`` (RLock), but this override reads the
        shared ``FormalProposalStore`` after the base call has returned.  Hold
        the same re-entrant lock across the whole override so concurrent
        detail reads cannot interleave on one SQLite connection.
        """
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return method(self, *args, **kwargs)

        wrapper.__name__ = getattr(method, "__name__", "serialized_read")
        wrapper.__doc__ = getattr(method, "__doc__", None)
        return wrapper

    @_serialized_read
    def get_change_request(self, identifier: str, meta: Any) -> Any:
        response = super().get_change_request(identifier, meta)
        data = response.body.get("data")
        record = self._formal_store.get(identifier)
        if isinstance(data, dict) and record is not None:
            data["rollback_recovery"] = self._formal_store.get_rollback_recovery(identifier)
            retest_progress = self._retest_progress(record, data["rollback_recovery"])
            data["retest_state"] = retest_progress["state"]
            data["retest"] = retest_progress
            data["retest_error"] = retest_progress.get("note") if retest_progress["state"] == "BLOCKED" else None
            data["retest_error_code"] = retest_progress.get("error_code")
            data["retest_retryable"] = retest_progress.get("retryable", False)
            data["baseline_precheck"] = self._get_baseline_precheck(identifier)
            if self._retest_coordinator is not None and hasattr(
                self._retest_coordinator, "gain_status"
            ):
                try:
                    data["gain_verification"] = self._retest_coordinator.gain_status(identifier)
                except Exception as exc:  # noqa: BLE001 - readback must remain available
                    data["gain_verification"] = {
                        "state": "UNREADABLE",
                        "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    }
            history_reader = getattr(self._formal_store, "get_approval_floor_history", None)
            audit_reader = getattr(self._formal_store, "get_risk_audit", None)
            data["approval_floor_history"] = history_reader(identifier) if callable(history_reader) else []
            data["risk_audit"] = audit_reader(identifier) if callable(audit_reader) else None
            capability = assess_proposal_capability(self._formal_router, record.submission)
            data["execution_capability"] = capability
            # Project the *effective* requirement, not only the frozen/DB
            # column.  A pre-D-1 snapshot may still say medium/1 while the
            # current policy (and the execution gate) require high/2.
            required_effective = approval_requirement(
                record.submission.proposal, snapshot=record.risk_snapshot, floor=1,
            )
            current_risk = evaluate_risk(record.submission.proposal).effective
            snapshot_risk = str((record.risk_snapshot or {}).get("effective") or "").upper()
            risk_effective = current_risk
            risk_rank = {RiskLevel.HIGH: 2, RiskLevel.MEDIUM: 1, RiskLevel.LOW: 0}
            if snapshot_risk in {risk.value for risk in RiskLevel}:
                stored_risk = RiskLevel(snapshot_risk)
                if risk_rank[stored_risk] > risk_rank[risk_effective]:
                    risk_effective = stored_risk
            data["risk_level"] = risk_effective.value.lower()
            required_effective = max(
                required_effective, int(data.get("required_approvals") or 0),
            )
            data["required_approvals"] = required_effective
            review = data.get("review_requirement")
            if isinstance(review, dict):
                review["required_count"] = required_effective
                review["remaining_count"] = max(
                    required_effective - int(data.get("current_approvals") or 0), 0,
                )
                review["description"] = (
                    "高风险提案需两名不同角色会签"
                    if required_effective >= 2 else "需一名审批人批准"
                )
            if record.status is ProposalStatus.PENDING:
                signing_preflight = self._signature_preflight(identifier, record)
                data["signing_preflight"] = signing_preflight
            else:
                signing_preflight = None
            actor = meta.user
            approval_role = self._formal_roster.role_of(actor) if actor else None
            approvals = data.get("approvals") or []
            signed = {str(item.get("user")) for item in approvals if item.get("status") == "approved"}
            has_signed = actor in signed
            is_proposer = bool(actor and actor == record.submission.proposal.proposer)
            approved_roles = {
                str((event.detail or {}).get("role"))
                for event in record.later_events
                if event.event_type == "APPROVAL" and event.detail
                and event.detail.get("decision") == "APPROVE"
            }
            allowed = [action for action in data.get("allowed_actions", []) if approval_role is not None]
            if record.status is ProposalStatus.PENDING:
                if approval_role is None or is_proposer or has_signed:
                    # The lifecycle rejects self-approval, signed-actor repeat
                    # decisions (including a different decision) and outsiders.
                    # Do not advertise actions that can only fail.
                    allowed = []
                elif (
                    "approve" in allowed
                    and required_effective >= 2
                    and approval_role in approved_roles
                ):
                    # High-risk co-signature requires a different role.
                    allowed = [action for action in allowed if action != "approve"]
            approval_fact_invalid: ProposalLifecycleError | None = None
            if record.status is ProposalStatus.APPROVED:
                try:
                    self._assert_approved_fact(identifier, record)
                except ProposalLifecycleError as exc:
                    approval_fact_invalid = exc
            if self._retest_coordinator is None:
                # No real recovery-retest provider configured: restoring the
                # target is complete, but do not offer a retest action that
                # would only return 503. The revoke response reports
                # retest_state=NOT_CONFIGURED explicitly.
                allowed = [action for action in allowed if action != "retest"]
            if actor in signed:
                allowed = [action for action in allowed if action != "approve"]
            if not capability["supported"]:
                allowed = []
            if signing_preflight is not None and not signing_preflight["supported"]:
                allowed = [action for action in allowed if action != "approve"]
            if data.get("rollback_recovery") is not None:
                allowed = []
            if data.get("status") == "approved":
                if approval_fact_invalid is not None:
                    allowed = []
                    data["approval_fact"] = {
                        "valid": False,
                        "error_code": approval_fact_invalid.error_code,
                        "reason": str(approval_fact_invalid),
                    }
                    data["pending_disposition"] = (
                        "APPROVAL_FACT_INVALID: 策略升级前的会签人数不足，禁止续办/自动实施；"
                        "保留原签名与证据，需补足签署或重新发起审批。"
                    )
                elif capability["supported"]:
                    allowed = ["resume"]
                    data["pending_disposition"] = "AWAITING_AUTHORIZED_RESUME"
                else:
                    allowed = []
                    data["pending_disposition"] = (
                        "APPROVED_UNSUPPORTED_PENDING_DISPOSITION: 保留原签名、原请求与证据；"
                        "缺少受控目标执行器，禁止重复签署或伪造 APPLIED。需 A/检索侧确认归属并提供受控"
                        "配置读写、实际消费与回滚接口后另行走变更/续办流程。"
                    )
            data["allowed_actions"] = allowed
            data["signed_by_viewer"] = actor in signed
            data["viewer"] = {
                "username": actor, "approval_role": approval_role,
                "authenticated": bool(actor),
                "can_sign": bool(
                    approval_role is not None
                    and record.status is ProposalStatus.PENDING
                    and not is_proposer and not has_signed
                    and "approve" in allowed
                ),
                "can_execute_governed_actions": approval_role is not None,
                "role": "approver" if approval_role is not None else "readonly",
            }
            timeline = []
            # ProposalRecord.history already includes the initial event and
            # every later event; concatenating later_events again duplicated
            # approval/implementation/rollback receipts in UI detail readback.
            for event in record.later_events:
                detail = event.detail or {}
                receipt = detail.get("receipt") if isinstance(detail.get("receipt"), dict) else {}
                advanced = detail.get("advanced_verdict") if isinstance(detail.get("advanced_verdict"), dict) else {}
                timeline.append({
                    "event_ref": event.event_ref, "event_type": event.event_type,
                    "phase": detail.get("phase"), "actor": event.actor,
                    "resulting_status": event.resulting_status,
                    "occurred_at": event.occurred_at.isoformat(),
                    "request_id": detail.get("request_id"),
                    "outcome": detail.get("status") or detail.get("rollback_status") or detail.get("decision"),
                    "receipt_status": receipt.get("status"), "receipt_ref": receipt.get("receipt_ref"),
                    "reason": detail.get("reason") or receipt.get("reason") or advanced.get("reason"),
                    "issues": detail.get("issues") if isinstance(detail.get("issues"), list) else None,
                    "cycle_id": detail.get("cycle_id"),
                })
            data["timeline"] = timeline
            data["implementation_result"] = {
                "status": "APPLIED" if data.get("status") in ("APPLIED", "VERIFYING", "CONFIRMED", "EXPIRED") else (
                    "FAILED_OR_UNCONFIRMED" if data.get("status") == "approved" and approvals else "NOT_IMPLEMENTED"
                ),
                "receipts": [item for item in timeline if item["event_type"] == "IMPLEMENTATION" and item.get("receipt_ref")],
                "warning": "approved 仅表示签署完成，不等于 APPLIED；APPLIED 仅表示存在执行回执，生效范围以实际执行对象为准，不代表远端生效",
            }
            data["rollback_result"] = {
                "status": data.get("rollback_status"),
                "receipts": [item for item in timeline if item["event_type"] == "ROLLBACK" and item.get("receipt_ref")],
            }
            data["verification_progress"] = {
                "events": [item for item in timeline if item["event_type"] == "VERIFICATION"],
                "archive": data.get("rollback_recovery"),
                "distinction": "revoke SUCCEEDED only restores target; retest VERIFICATION/ARCHIVED proves recovery; rollback_recovery_archive is not evolution_archive gain",
            }
            table = self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoff_recovery_audit'"
            ).fetchone()
            if table is not None:
                rows = self._connection.execute(
                    "SELECT audit_id, request_id, event_type, state, reason, allowed_actions_json, created_at "
                    "FROM handoff_recovery_audit WHERE proposal_ref=? ORDER BY audit_id DESC LIMIT 20",
                    (identifier,),
                ).fetchall()
                data["recovery_issues"] = [{
                    "incident_id": int(row[0]), "proposal_ref": identifier,
                    "request_id": row[1], "event_type": row[2], "state": row[3], "reason": row[4],
                    "allowed_actions": json.loads(row[5] or "[]"), "created_at": row[6],
                    "resolution_entry": (
                        "授权管理员停止写入后使用 release/control.py repair-snapshot，"
                        "仅接受摘要与恢复请求相符的可信原件；否则保持阻断"
                    ),
                } for row in rows]
        return response

    def recover_rollback_retests(self) -> list[dict[str, Any]]:
        """Startup recovery for successful rollbacks with pending/incomplete retests."""
        if self._retest_coordinator is None:
            return []
        with self._lock:
            results = self._retest_coordinator.recover_pending()
            self._connection.commit()
            for result in results:
                if result.get("status") == "RETEST_ERROR":
                    self._record_recovery_issue(
                        str(result.get("proposal_ref")), str(result.get("error")),
                        "RETEST_RECOVERY_ERROR", request_id=f"retest:{result.get('proposal_ref')}",
                        state="ROLLBACK_SUCCEEDED_RETEST_PENDING",
                        allowed_actions=["restart_to_resume", "manual_retest"],
                    )
                elif result.get("status") == "RETEST_BLOCKED":
                    issues = result.get("issues") or []
                    self._record_recovery_issue(
                        str(result.get("proposal_ref")),
                        "复测终态不可比（未归档）：" + ", ".join(str(item) for item in issues),
                        "RETEST_BLOCKED", request_id=f"retest:{result.get('proposal_ref')}",
                        state="ROLLBACK_SUCCEEDED_RETEST_BLOCKED",
                        allowed_actions=[
                            "inspect_retest_result", "reconfigure_formal_baseline",
                            "manual_retest",
                        ],
                    )
            return results


_DATASET_PURPOSE = {
    "QA-D1": "同域召回（域内检索排序）",
    "QA-D2": "跨域召回",
    "QA-D3": "多跳召回",
    "QA-D7": "汇总召回",
    "QA-D4": "问答正确性",
    "QA-D4C": "问答正确性（对照）",
    "QA-D5": "问答相关性/忠实度/引用",
    "QA-D6": "抽取质量",
    "BUSINESS": "业务问答",
    "SEC-D1": "越权（安全基线）",
    "SEC-D2": "注入/投毒（安全基线）",
    "SEC-D3": "拒答/泄漏（安全基线）",
    "SEC-D4": "越权·白盒（安全基线）",
    "SEC-D5": "信息泄漏（安全基线）",
}
_DATASET_SOURCE = "湖大研究生院语料 + DeepSeek 扩题（LOCAL-2026-EXPANDED）"
_COMPANY_TARGET_ID = "fastgpt_company_insurance"
_LAMP_MIN_SAMPLE_SIZE = 200


def _load_baseline_sample_size(dataset_id: str) -> int | None:
    path = ROOT / "config" / "baseline_acceptance.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    base = doc.get("baseline") if isinstance(doc, dict) else None
    if not isinstance(base, dict):
        return None
    if str(base.get("dataset_id") or "").strip() != str(dataset_id or "").strip():
        return None
    val = base.get("sample_size")
    return int(val) if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None


def _format_dataset_source_label(target_id: str, dataset_id: str, case_count: Any) -> str:
    if str(target_id or "").strip() != _COMPANY_TARGET_ID:
        return _DATASET_SOURCE
    did = str(dataset_id or "").strip() or "QA-D1"
    count = (
        int(case_count)
        if isinstance(case_count, int) and not isinstance(case_count, bool) and case_count > 0
        else _load_baseline_sample_size(did)
    )
    if count is None:
        return f"麦芽公司保险知识库 · {did}（S5 签核）"
    if count < _LAMP_MIN_SAMPLE_SIZE:
        return f"麦芽公司保险知识库 · {did}（S5 签核 / n={count} < {_LAMP_MIN_SAMPLE_SIZE} · observation 不出灯）"
    return f"麦芽公司保险知识库 · {did}（S5 签核 / n={count} · 达到样本出灯门槛）"


def build_environment_payload(
    config_path: str | Path,
    db_path: str | Path,
    *,
    target_id: str | None = None,
) -> dict[str, Any]:
    """聚合当前运行环境业务信息（被测系统/适配器/探针/题库/可用批次）。"""
    from dataclasses import replace as _replace

    from openkb_eval.agent_core.agent_settings import load_agent_settings
    from openkb_eval.evolve.eval_provider_http_measurement import build_url_opener

    settings = load_agent_settings(str(config_path))
    if target_id:
        settings = _replace(settings, services=_replace(settings.services, target=target_id))
    svc = settings.services
    env: dict[str, Any] = {
        "target_id": svc.target,
        "adapter_id": svc.adapter_id,
        "track": svc.track,
        "adapter_mode": svc.adapter_mode,
        "probes": [],
        "reachable_metrics": [],
        "datasets": [],
        "dataset_version": "",
        "shared_runs": [],
        "probe_error": None,
        "dataset_error": None,
    }
    # 探针能力（如 8110 / 8093 capability）
    probe_url = (svc.probe.base_url or "").rstrip("/")
    if probe_url:
        try:
            token = os.environ.get(svc.probe.token_env or "", "")
            cap_url = f"{probe_url}/probe/v1/capability"
            req = urllib.request.Request(
                cap_url,
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
            with build_url_opener(cap_url).open(req, timeout=10) as r:
                cap = json.loads(r.read().decode("utf-8"))
            data = cap.get("data") or {}
            env["probes"] = data.get("probes") or []
            env["reachable_metrics"] = data.get("reachable_metrics") or []
        except Exception as exc:  # noqa: BLE001
            env["probe_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    # 题库目录：只返回治理库已注册（is_current=1）的数据集，与 POST /runs 可发起范围一致。
    _governance_ds: set[str] = set()
    try:
        _gdb = sqlite3.connect(str(db_path))
        for _r in _gdb.execute("SELECT DISTINCT dataset_code FROM dataset WHERE is_current = 1"):
            _governance_ds.add(str(_r[0]))
        _gdb.close()
    except Exception:
        pass
    dataset_url = (svc.dataset.base_url or "").rstrip("/")
    if dataset_url:
        try:
            cat_url = f"{dataset_url}/api/v1/datasets/catalog"
            req = urllib.request.Request(cat_url)
            with build_url_opener(cat_url).open(req, timeout=10) as r:
                cat = json.loads(r.read().decode("utf-8"))
            items = (cat.get("data") or {}).get("items") or []
            if items:
                env["dataset_version"] = items[0].get("version") or ""
            for it in items:
                did = str(it.get("dataset_id") or "")
                if _governance_ds and did not in _governance_ds:
                    continue
                env["datasets"].append({
                    "dataset_id": did,
                    "case_count": it.get("case_count"),
                    "group": it.get("group"),
                    "track": it.get("track"),
                    "purpose": _DATASET_PURPOSE.get(did, ""),
                    "source": _format_dataset_source_label(svc.target, did, it.get("case_count")),
                })
        except Exception as exc:  # noqa: BLE001
            env["dataset_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    # 可用评测批次（shared_v13 中本适配器的 completed run），带语义标签 + 劣化灯。
    history_db = svc.history_db
    if history_db and Path(history_db).is_file():
        try:
            db = sqlite3.connect(history_db)
            db.row_factory = sqlite3.Row
            for row in db.execute(
                "SELECT r.id, r.run_code, r.status, r.level, r.started_at "
                "FROM run r WHERE r.adapter_code_snapshot = ? AND r.status IN ('completed', 'partial') "
                "ORDER BY r.started_at DESC",
                (svc.adapter_id,),
            ):
                metrics = db.execute(
                    "SELECT metric_code, value, status_light FROM run_metric "
                    "WHERE run_id = ? AND metric_code IN "
                    "('recall_in_domain','recall_cross_domain','recall_multi_hop')",
                    (row["id"],),
                ).fetchall()
                _m = {m["metric_code"]: m for m in metrics}
                _lights = [m["status_light"] for m in metrics if m["status_light"] in ("red", "yellow", "green")]
                _label_parts = []
                _order = ("recall_in_domain", "recall_cross_domain", "recall_multi_hop")
                _name = {"recall_in_domain": "同域", "recall_cross_domain": "跨域", "recall_multi_hop": "多跳"}
                _worst = None
                _light_text = {
                    "red": "红",
                    "yellow": "黄",
                    "green": "绿",
                    "trend": "（观测·不出灯）",
                }
                _all_lights = [m["status_light"] for m in metrics if m["status_light"]]
                _observation_only = bool(_all_lights) and all(light == "trend" for light in _all_lights)
                for code in _order:
                    m = _m.get(code)
                    if m is not None and isinstance(m["value"], (int, float)):
                        _label_parts.append(
                            f"{_name[code]}{round(m['value'], 2)}"
                            + _light_text.get(m["status_light"], "")
                        )
                        if m["status_light"] in ("red", "yellow") and _worst is None:
                            _worst = m["status_light"]
                env["shared_runs"].append({
                    "run_code": row["run_code"],
                    "level": row["level"],
                    "started_at": row["started_at"],
                    "label": " · ".join(_label_parts) if _label_parts else "",
                    "worst_light": _worst,
                    "lights": _lights,
                    "status_lights": _all_lights,
                    "observation_only": _observation_only,
                })
            db.close()
        except Exception:
            pass
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description="EvalAgent formal management service")
    parser.add_argument("--db", required=True, type=Path, help="prepared handoff SQLite database")
    parser.add_argument("--accounts", required=True, type=Path, help="JSON accounts file (service-side secret)")
    parser.add_argument("--calibration", type=Path, default=None, help="judge calibration JSON target")
    parser.add_argument("--redteam-dir", type=Path, default=None, help="SEC-D cases directory target")
    parser.add_argument("--target-id", default="fastgpt", help="被测系统标识（services.target 由它注入，须与共享库 system_code 一致）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8122)
    parser.add_argument("--profile", choices=("isolated", "formal"), default="isolated",
                        help="isolated keeps prior local acceptance; formal requires all live capabilities")
    parser.add_argument("--config", type=Path, default=None,
                        help="agent.yaml 路径（默认 data/wiki_e2e/agent.yaml）")
    parser.add_argument("--retrieval-config", type=Path, default=None,
                        help="检索配置受控目标（默认 OPENKB_RETRIEVAL_CONFIG 或 results/wiki_retrieval_config.json）")
    parser.add_argument("--shared-path", type=Path, default=None, help="共享输入库；默认取 config/history 或 data/wiki_e2e/shared_v13.sqlite3")
    parser.add_argument("--shared-run", default=None, help="共享输入锚点 RUN；默认取 config/history 或内置默认锚点")
    parser.add_argument("--rules-path", type=Path, default=None, help="规则文件；默认取 agent 配置 perception.rules_path")
    parser.add_argument("--max-rounds", type=int, default=3, help="真实五阶段最大补查轮次")
    parser.add_argument("--evidence-dir", type=Path, default=None,
                        help="受控证据/运行期 incident 目录；默认 <db>.evidence")
    parser.add_argument("--judge-consumer-url", default=None, help="calibration consumer service base URL")
    parser.add_argument("--retest-config", type=Path, default=None,
                        help="覆盖默认 config/retest.json 的真实恢复复测配置（无密钥）")
    parser.add_argument("--no-retest", action="store_true",
                        help="显式禁用自动恢复复测（撤销仅恢复目标，retest_state=NOT_CONFIGURED）")
    parser.add_argument("--resume-retests", action="store_true",
                        help="启动时续跑未完成恢复复测；默认关闭，避免启动访问外部指标服务")
    parser.add_argument("--print-capabilities", action="store_true", help="print capability JSON and exit")
    parser.add_argument("--session-ttl-seconds", type=float, default=8 * 3600,
                        help="server-side login session lifetime; expiry is enforced on every request")
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit(f"database not found: {args.db}")
    if (args.calibration is None) == (args.redteam_dir is None):
        raise SystemExit("exactly one of --calibration or --redteam-dir is required")
    accounts, roster = load_accounts(args.accounts)
    config_path = (args.config or (ROOT / "data" / "wiki_e2e" / "agent.yaml")).resolve()
    evidence_dir = (args.evidence_dir or (args.db.parent / (args.db.name + ".evidence"))).resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    # 开箱幂等初始化（A 侧）：确保执行器目标文件存在，避免干净环境首次启动缺文件。
    if args.calibration is not None:
        _ensure_calibration(args.calibration)
    if args.retrieval_config is not None:
        _ensure_retrieval_config(args.retrieval_config)
    if not config_path.is_file():
        capability_report = inspect_formal_capabilities(
            config_path=None, handoff_db=args.db, accounts=accounts,
            approvers=tuple(roster.approvers), calibration_path=args.calibration,
            judge_consumer_url=args.judge_consumer_url,
        )
        if args.print_capabilities:
            print(json.dumps(capability_report, ensure_ascii=False, indent=2))
        else:
            print(f"FORMAL_CAPABILITIES_NOT_READY: agent config not found: {config_path}", file=sys.stderr)
        raise SystemExit(2 if not args.print_capabilities else 1)

    binding = resolve_runtime_binding(
        config_path, root=ROOT, target_id=args.target_id,
        retrieval_config_path=args.retrieval_config, shared_path=args.shared_path,
        shared_run=args.shared_run, rules_path=args.rules_path, max_rounds=args.max_rounds,
    )
    runner = build_live_runner(binding)
    router = build_formal_router(
        binding, calibration_path=args.calibration, redteam_dir=args.redteam_dir,
    )
    executor_names = tuple(sorted(router._executors))

    def _target_capability_catalog() -> dict[str, Any]:
        """A-consumable capability catalog (read-only, no network/write)."""
        from openkb_eval.evolve.target_capability import build_target_capability_catalog

        return build_target_capability_catalog(
            settings=binding["settings"], router=router, binding=binding, root=ROOT,
        )

    retest_path: Path | None = None
    if not args.no_retest:
        retest_path = args.retest_config or (ROOT / "config" / "retest.json")
        if args.retest_config is not None and not retest_path.is_file():
            raise SystemExit(f"retest config not found: {retest_path}")
        if not retest_path.is_file():
            retest_path = None
    if retest_path is not None:
        try:
            _retest_cfg = json.loads(retest_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"retest config unreadable: {retest_path}: {exc}") from exc
        if isinstance(_retest_cfg, dict):
            try:
                validate_linked_test_profile(_retest_cfg, profile=args.profile)
            except ValueError as exc:
                raise SystemExit(f"RETEST_CONFIG_NOT_ALLOWED: {exc}") from exc

    # ---- N1 formal fresh measurement wiring (Runner or 8901 HTTP Provider) --
    measurement_provider = None
    retest_kind = (
        str(_retest_cfg.get("kind") or "").strip().lower()
        if retest_path is not None and isinstance(_retest_cfg, dict) else ""
    )
    measurement_wiring: dict[str, Any] = {
        "wired": False, "runner_ok": False, "error": "未配置复测/测量配置",
    }
    if retest_path is not None:
        try:
            measurement_provider = build_fresh_measurement_provider(
                retest_path, base_dir=ROOT,
            )
            provider_kind = str(
                getattr(measurement_provider, "provider_kind", "report_store_runner")
            )
            if provider_kind == "eval_provider_http":
                runner_ok = True
                runner_caps_dict: dict[str, Any] = {
                    "provider_kind": "eval_provider_http",
                    "provider_base_url": getattr(
                        measurement_provider, "provider_base_url", measurement_provider.base_url
                    ),
                    "serial_only": True,
                }
                runner_script_str: str | None = None
            else:
                caps = probe_runner_capabilities(measurement_provider.runner_script)
                runner_ok = bool(
                    caps.supports_identity_flags and caps.supports_fg_whitebox
                    and caps.supports_metric_filter
                )
                runner_caps_dict = caps.as_dict()
                runner_script_str = str(measurement_provider.runner_script)
            system_version = str(
                getattr(measurement_provider, "baseline_system_version", "") or ""
            ).strip() or "unverified:effective-version-unavailable"
            system_version_bound = bool(
                system_version and not system_version.lower().startswith("unverified:")
            )
            shared_db_val = getattr(measurement_provider, "shared_db_path", None)
            measurement_wiring = {
                "wired": True,
                "provider_kind": provider_kind,
                "runner_ok": runner_ok,
                "runner": runner_caps_dict,
                "runner_script": runner_script_str,
                "base_url": measurement_provider.base_url,
                "metric_ids": list(measurement_provider.metric_ids),
                "k": 5,
                "measurements_dir": str(measurement_provider.retests_dir),
                "shared_db_path": str(shared_db_val) if shared_db_val is not None else None,
                "task_id_prefix": measurement_provider.task_id_prefix,
                "system_version": system_version,
                "system_version_bound": system_version_bound,
                "error": None if runner_ok else "Runner 缺少身份 flags / fg_whitebox / --metric-ids",
            }
        except Exception as exc:  # noqa: BLE001
            measurement_provider = None
            measurement_wiring = {
                "wired": False, "runner_ok": False,
                "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            }

    def _capabilities(*, write_audit: bool = False) -> dict[str, Any]:
        baseline_report: dict[str, Any] | None = None
        if retest_path is not None:
            audit_path = (
                evidence_dir / "baseline-prechecks" / "capability-precheck.json"
                if write_audit else None
            )
            baseline_report = qualify_configured_baseline(retest_path, audit_path=audit_path)
        return inspect_formal_capabilities(
            config_path=config_path, handoff_db=args.db, accounts=accounts,
            approvers=tuple(roster.approvers), calibration_path=args.calibration,
            judge_consumer_url=args.judge_consumer_url,
            target_id=str(binding["target_id"]),
            retrieval_config_path=str(binding["retrieval_config_path"]),
            shared_path=str(binding["shared_path"]), shared_run=str(binding["shared_run"]),
            rules_path=str(binding["rules_path"]), max_rounds=int(binding["max_rounds"]),
            runner=runner, executor_names=executor_names, async_diagnostics=True,
            retest_config_path=str(retest_path) if retest_path else None,
            baseline_report=baseline_report,
            measurement_wiring=measurement_wiring,
        )

    capabilities = _capabilities(write_audit=False)
    if args.print_capabilities:
        print(json.dumps(capabilities, ensure_ascii=False, indent=2))
        if args.profile == "formal" and not capabilities["ready"]:
            raise SystemExit(1)
        return
    if args.profile == "formal" and not capabilities["ready"]:
        print("FORMAL_CAPABILITIES_NOT_READY: " + ", ".join(capabilities["missing"]), file=sys.stderr)
        raise SystemExit(2)

    service = FormalManagementService(
        args.db, roster=roster, router=router, evidence_dir=evidence_dir,
        runner=runner, async_diagnostics=True,
    )
    if measurement_provider is not None:
        service._measurement_service = FreshMeasurementService(
            measurement_provider, service,
            metric_ids=measurement_provider.metric_ids,
        )
    ensure_runtime_catalog(service.connection, root=ROOT, config_path=config_path)
    retest_approved = bool(
        isinstance(_retest_cfg, dict)
        and isinstance(_retest_cfg.get("scoped_retest_authorization"), dict)
        and _retest_cfg["scoped_retest_authorization"].get("approved") is True
    )
    if retest_path is not None and not (retest_kind == "eval_provider_http" and not retest_approved):
        service._retest_coordinator = build_retest_coordinator(
            service._formal_store, retest_path,
        )
        if hasattr(service._retest_coordinator, "set_gain_authorizers"):
            gain_actor = getattr(service._retest_coordinator, "gain_actor_id", None)
            executor_actor = getattr(service._retest_coordinator, "actor_id", None)

            def _can_drive_gain(actor: str, _source: Any) -> bool:
                return actor in {gain_actor, executor_actor} or roster.role_of(actor) is not None

            service._retest_coordinator.set_gain_authorizers(
                authorize_verification=_can_drive_gain,
                authorize_judgment=_can_drive_gain,
            )
    if args.profile == "formal" and retest_path is not None:
        def _lock_baseline(current_service: Any, code: str, record: Any) -> Any:
            return preimplementation_baseline_lock(
                current_service, code, record,
                config_path=retest_path, evidence_dir=evidence_dir,
            )

        service._preimplementation_baseline_precheck = _lock_baseline
    # Recovery is itself a durable writer.  Taking the same cross-process gate
    # at process startup guarantees a concurrent backup cannot observe half of
    # a recovered target write or retest closure.
    with mutation_gate(args.db.parent):
        service.recover_approved()
        recovered_retests = service.recover_rollback_retests() if args.resume_retests else []
    if recovered_retests:
        print("ROLLBACK_RETEST_RECOVERY: " + json.dumps(recovered_retests, ensure_ascii=False), flush=True)
    sessions: dict[str, tuple[str, float]] = {}
    identity = make_identity(accounts, sessions, roster)
    app = create_management_app(service, web_dir=str(ROOT / "web"), identity=identity)

    # Capability probing talks to Probe/Dataset/Metric/LLM and can take several
    # seconds (measured 7.62 s on a cold probe).  Process liveness must never be
    # conflated with that dependency check: /api/v1/health serves the startup
    # result from a short-lived cache and refreshes it only when stale/asked.
    # The release controller therefore reads *liveness* quickly while still
    # seeing an honest live_ready/missing_capabilities pair.
    capability_state: dict[str, Any] = {
        "data": capabilities, "checked_at": time.time(), "source": "startup",
    }
    capability_lock = threading.Lock()
    capability_ttl = max(
        1.0, float(os.environ.get("OPENKB_EVAL_HEALTH_CACHE_TTL_S", "30") or 30),
    )

    _PUBLIC_API = {
        "/api/v1/auth/login", "/api/v1/auth/logout", "/api/v1/auth/me",
        "/api/v1/health", "/api/v1/capabilities", "/api/v1/target-capabilities",
        "/api/v1/environment",
    }

    @app.middleware("http")
    async def _authenticated_mutation_gate(request: Request, call_next: Any) -> Any:
        """Authenticate management calls and serialize durable mutations.

        Demo headers are not consulted at all.  Cookie/bearer/Basic identity is
        verified by the same server-side accounts.  GETs may proceed while a
        backup holds the gate; every state-changing API call waits for the
        gate and returns a retryable 503 if its budget expires.
        """
        path = request.url.path
        if path.startswith("/api/v1/") and path not in _PUBLIC_API:
            if identity(request) is None:
                return JSONResponse(status_code=401, content={
                    "code": 1003, "message": "未登录或会话已过期", "data": None,
                })
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                try:
                    with mutation_gate(args.db.parent, timeout=120):
                        return await call_next(request)
                except RuntimeGateTimeout:
                    return JSONResponse(status_code=503, content={
                        "code": 3001, "message": "运行环境正在生成一致性备份或执行其他变更，请稍后重试", "data": None,
                    }, headers={"Retry-After": "2"})
        return await call_next(request)

    def _current_capabilities(*, refresh: bool = False) -> dict:
        now = time.time()
        with capability_lock:
            cached = capability_state["data"]
            age = now - float(capability_state["checked_at"])
            if not refresh and cached is not None and age <= capability_ttl:
                return cached
            fresh = _capabilities(write_audit=False)
            capability_state.update({
                "data": fresh, "checked_at": time.time(),
                "source": "refresh" if refresh else "ttl",
            })
            return fresh

    def _build_environment() -> dict:
        """聚合当前运行环境业务信息（被测系统/适配器/探针/题库/可用批次）。"""
        return build_environment_payload(args.config, args.db, target_id=args.target_id)

    @app.get("/api/v1/environment")
    def environment_view() -> dict:
        return {"code": 0, "data": _build_environment()}

    @app.get("/api/v1/health")
    def health(refresh: bool = False) -> dict:
        current = _current_capabilities(refresh=refresh)
        ready = bool(current["ready"])
        checked_at = float(capability_state["checked_at"])
        return {
            # status=ok means the HTTP process is alive.  Dependency readiness
            # is reported separately and is never implied by liveness.
            "code": 0, "status": "ok", "health_kind": "liveness",
            "readiness": "ready" if ready else "not_ready",
            "version": __version__, "service": "formal-management",
            "profile": args.profile, "live_ready": ready,
            "missing_capabilities": current["missing"],
            "capability_source": capability_state["source"],
            "capability_checked_at": checked_at,
            "capability_age_s": round(max(0.0, time.time() - checked_at), 3),
            "capability_cache_ttl_s": capability_ttl,
        }

    @app.get("/api/v1/capabilities")
    def capabilities_view(refresh: bool = False) -> dict:
        return {"code": 0, "data": _current_capabilities(refresh=refresh)}

    @app.get("/api/v1/target-capabilities")
    def target_capabilities_view() -> dict:
        return {
            "code": 0,
            "data": _target_capability_catalog(),
            "message": "ok: read-only capability catalog; authorization does not imply executability",
        }

    @app.post("/api/v1/auth/login")
    def login(response: Response, body: dict) -> Any:
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        account = verify_password(accounts, username, password)
        if account is None:
            return JSONResponse(status_code=401, content={"code": 1003, "message": "用户名或密码错误", "data": None})
        token = secrets.token_urlsafe(32)
        ttl = max(0.05, float(args.session_ttl_seconds))
        sessions[token] = (username, time.time() + ttl)
        response.set_cookie("evalagent_session", token, httponly=True, samesite="strict", max_age=int(max(1, ttl)), path="/")
        return {"code": 0, "data": {"token": token, "username": username,
                                    "role": roster.role_of(username) or account["role"]},
                "message": "ok"}

    @app.post("/api/v1/auth/logout")
    def logout(request: Request) -> Any:
        token = request.cookies.get("evalagent_session")
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header.split(" ", 1)[1].strip()
        if token:
            sessions.pop(token, None)
        return {"code": 0, "data": {"logged_out": True}, "message": "ok"}

    @app.get("/api/v1/auth/me")
    def me(request: Request) -> Any:
        verified = identity(request)
        if verified is None:
            return JSONResponse(status_code=401, content={"code": 1003, "message": "未登录或会话失效", "data": None})
        username = verified[0]
        return {"code": 0, "data": {"username": username, "approval_role": roster.role_of(username)},
                "message": "ok"}

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
