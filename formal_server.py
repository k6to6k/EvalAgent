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
from openkb_eval.agent_core.models import ProposalStatus, change_component  # noqa: E402
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.change_executor_router import build_change_executor_router  # noqa: E402
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore  # noqa: E402
from openkb_eval.evolve.management.api_app import create_management_app  # noqa: E402
from openkb_eval.evolve.management.service import ManagementService, run_shared_diagnostics  # noqa: E402
from openkb_eval.evolve.proposal_lifecycle import (  # noqa: E402
    ApprovalDecision, ImplementationRequest, ProposalLifecycleService,
    ProposalLifecycleError, RollbackRequest, _rollback_events,
)
from openkb_eval.evolve.management.common import ApiError, require_object, success  # noqa: E402
from openkb_eval.evolve.formal_assembly import inspect_formal_capabilities  # noqa: E402
from openkb_eval.evolve.runtime_gate import RuntimeGateTimeout, mutation_gate  # noqa: E402
from openkb_eval.evolve.proposal_capability import assess_proposal_capability  # noqa: E402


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
        if (
            stored_status != "approved" or required < 1
            or stored_count != len(approvals) or len(actors) < required
            or (required >= 2 and len(roles) < required)
        ):
            raise ProposalLifecycleError(
                "APPROVAL_FACT_INVALID", "审批人数、角色或正式状态不一致，不能补录或实施",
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
                    return success({
                        "chg_id": identifier, "action": "revoke", "run_code": receipt_ref,
                        "status": record.rollback_status.value, "replayed": True,
                        "retest_state": "ARCHIVED",
                        "retest": {"status": "ROLLED_BACK_ARCHIVED", "task_id": recovery.get("task_id"),
                                   "cycle_id": recovery.get("cycle_id"), "archive": recovery, "replayed": True},
                        "retest_error": None,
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
            retest_result: dict[str, Any] | None = None
            retest_error: str | None = None
            retest_state = "NOT_CONFIGURED"
            if self._retest_coordinator is not None:
                retest_state = "PENDING"
                try:
                    retest_result = self._retest_coordinator.after_revoke(
                        identifier, reason=reason,
                    )
                    self._connection.commit()
                    retest_state = (
                        "ARCHIVED" if retest_result.get("status") == "ROLLED_BACK_ARCHIVED"
                        else "PENDING"
                    )
                except Exception as exc:
                    self._connection.rollback()
                    retest_error = f"{type(exc).__name__}: {exc}"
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
                            "retest": retest_result, "retest_error": retest_error},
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
                raise ApiError(3001, f"复测未完成：{exc}", http_status=409) from exc
            except Exception as exc:
                self._connection.rollback()
                raise ApiError(3001, f"复测未完成：{type(exc).__name__}: {exc}") from exc
            return success({
                "chg_id": identifier, "action": "retest", "run_code": result.get("task_id"),
                "status": result.get("status"), "retest": result,
            }, message="复测已归档" if result.get("status") == "ROLLED_BACK_ARCHIVED" else "复测已派发",
               meta=meta)

    def get_change_request(self, identifier: str, meta: Any) -> Any:
        response = super().get_change_request(identifier, meta)
        data = response.body.get("data")
        record = self._formal_store.get(identifier)
        if isinstance(data, dict) and record is not None:
            data["rollback_recovery"] = self._formal_store.get_rollback_recovery(identifier)
            capability = assess_proposal_capability(self._formal_router, record.submission)
            data["execution_capability"] = capability
            if record.status is ProposalStatus.PENDING:
                signing_preflight = self._signature_preflight(identifier, record)
                data["signing_preflight"] = signing_preflight
            else:
                signing_preflight = None
            actor = meta.user
            approval_role = self._formal_roster.role_of(actor) if actor else None
            approvals = data.get("approvals") or []
            signed = {str(item.get("user")) for item in approvals if item.get("status") == "approved"}
            allowed = [action for action in data.get("allowed_actions", []) if approval_role is not None]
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
                allowed = ["resume"] if capability["supported"] else []
                data["pending_disposition"] = (
                    "AWAITING_AUTHORIZED_RESUME"
                    if capability["supported"] else
                    "APPROVED_UNSUPPORTED_PENDING_DISPOSITION: 保留原签名、原请求与证据；"
                    "缺少受控目标执行器，禁止重复签署或伪造 APPLIED。需 A/检索侧确认归属并提供受控"
                    "配置读写、实际消费与回滚接口后另行走变更/续办流程。"
                )
            data["allowed_actions"] = allowed
            data["signed_by_viewer"] = actor in signed
            data["viewer"] = {
                "username": actor, "approval_role": approval_role,
                "authenticated": bool(actor), "can_sign": approval_role is not None,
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
                "warning": "approved 仅表示签署完成，不等于 APPLIED；仅真实执行回执可以确认生效",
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
            return results


def main() -> None:
    parser = argparse.ArgumentParser(description="EvalAgent formal management service")
    parser.add_argument("--db", required=True, type=Path, help="prepared handoff SQLite database")
    parser.add_argument("--accounts", required=True, type=Path, help="JSON accounts file (service-side secret)")
    parser.add_argument("--calibration", type=Path, default=None, help="judge calibration JSON target")
    parser.add_argument("--redteam-dir", type=Path, default=None, help="SEC-D cases directory target")
    parser.add_argument("--retrieval-config", type=Path, default=None,
                        help="retrieval config JSON target (wiki retrieval_config 提案的真实实施对象)")
    parser.add_argument("--evidence-dir", type=Path, default=None,
                        help="受控证据根目录（默认 ROOT/results/evidence，对齐 serve_agent；证据 payload_ref 必须落在此根内）")
    parser.add_argument("--target-id", default="fastgpt", help="被测系统标识（services.target 由它注入，须与共享库 system_code 一致）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8122)
    parser.add_argument("--profile", choices=("isolated", "formal"), default="isolated",
                        help="isolated keeps prior local acceptance; formal requires all live capabilities")
    parser.add_argument("--config", type=Path, default=None, help="agent.yaml path for formal profile/capabilities")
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
    # 开箱幂等初始化（对齐 serve_agent）：确保执行器目标文件存在，避免干净环境首次启动缺文件。
    if args.calibration is not None:
        _ensure_calibration(args.calibration)
    if args.retrieval_config is not None:
        _ensure_retrieval_config(args.retrieval_config)
    capabilities = inspect_formal_capabilities(
        config_path=args.config, handoff_db=args.db, accounts=accounts,
        approvers=tuple(roster.approvers), calibration_path=args.calibration,
        judge_consumer_url=args.judge_consumer_url, target_id=args.target_id,
    )
    if args.print_capabilities:
        print(json.dumps(capabilities, ensure_ascii=False, indent=2))
        if args.profile == "formal" and not capabilities["ready"]:
            raise SystemExit(1)
        return
    if args.profile == "formal" and not capabilities["ready"]:
        print("FORMAL_CAPABILITIES_NOT_READY: " + ", ".join(capabilities["missing"]), file=sys.stderr)
        raise SystemExit(2)
    router = build_change_executor_router(
        target_id=args.target_id,
        calibration_path=args.calibration,
        redteam_dir=args.redteam_dir,
        retrieval_config_path=args.retrieval_config,
    )
    evidence_dir = args.evidence_dir or (ROOT / "results" / "evidence")
    # 注入真实共享库 runner：让 formal 入口也能在网页「发起评测」时真实跑五阶段
    # （真实三服务 + 真实 LLM），与 serve_agent(8001) 对齐；否则回退默认 Mock 合成场景。
    service = FormalManagementService(
        args.db, roster=roster, router=router, evidence_dir=evidence_dir,
        runner=run_shared_diagnostics, async_diagnostics=True,
        settings_path=args.config, target_id=args.target_id,
    )
    retest_path: Path | None = None
    if not args.no_retest:
        retest_path = args.retest_config or (ROOT / "config" / "retest.json")
        if args.retest_config is not None and not retest_path.is_file():
            raise SystemExit(f"retest config not found: {retest_path}")
        if not retest_path.is_file():
            retest_path = None
    if retest_path is not None:
        service._retest_coordinator = build_retest_coordinator(
            service._formal_store, retest_path,
        )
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

    _PUBLIC_API = {
        "/api/v1/auth/login", "/api/v1/auth/logout", "/api/v1/auth/me",
        "/api/v1/health", "/api/v1/capabilities", "/api/v1/environment",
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

    def _current_capabilities() -> dict:
        return inspect_formal_capabilities(
            config_path=args.config, handoff_db=args.db, accounts=accounts,
            approvers=tuple(roster.approvers), calibration_path=args.calibration,
            judge_consumer_url=args.judge_consumer_url, target_id=args.target_id,
        )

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

    def _build_environment() -> dict:
        """聚合当前运行环境业务信息（被测系统/适配器/探针/题库/可用批次）。"""
        from openkb_eval.agent_core.agent_settings import load_agent_settings
        from dataclasses import replace as _replace
        settings = load_agent_settings(str(args.config))
        if args.target_id:
            settings = _replace(settings, services=_replace(settings.services, target=args.target_id))
        svc = settings.services
        _opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        env = {
            "target_id": svc.target,
            "adapter_id": svc.adapter_id,
            "track": svc.track,
            "adapter_mode": svc.adapter_mode,
            "probes": [],
            "reachable_metrics": [],
            "datasets": [],
            "dataset_version": "",
            "shared_runs": [],
        }
        # 探针能力（8110 capability）
        probe_url = (svc.probe.base_url or "").rstrip("/")
        if probe_url:
            try:
                token = os.environ.get(svc.probe.token_env or "", "")
                req = urllib.request.Request(
                    f"{probe_url}/probe/v1/capability",
                    headers={"Authorization": f"Bearer {token}"} if token else {},
                )
                with _opener.open(req, timeout=10) as r:
                    cap = json.loads(r.read().decode("utf-8"))
                data = cap.get("data") or {}
                env["probes"] = data.get("probes") or []
                env["reachable_metrics"] = data.get("reachable_metrics") or []
            except Exception:
                pass
        # 题库目录：只返回治理库已注册（is_current=1）的数据集，与 POST /runs 可发起范围一致。
        _governance_ds: set[str] = set()
        try:
            _gdb = sqlite3.connect(str(args.db))
            for _r in _gdb.execute("SELECT DISTINCT dataset_code FROM dataset WHERE is_current = 1"):
                _governance_ds.add(str(_r[0]))
            _gdb.close()
        except Exception:
            pass
        dataset_url = (svc.dataset.base_url or "").rstrip("/")
        if dataset_url:
            try:
                req = urllib.request.Request(f"{dataset_url}/api/v1/datasets/catalog")
                with _opener.open(req, timeout=10) as r:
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
                        "source": _DATASET_SOURCE,
                    })
            except Exception:
                pass
        # 可用评测批次（shared_v13 中本适配器的 completed run），带语义标签 + 劣化灯。
        history_db = svc.history_db
        if history_db and Path(history_db).is_file():
            try:
                db = sqlite3.connect(history_db)
                db.row_factory = sqlite3.Row
                for row in db.execute(
                    "SELECT r.id, r.run_code, r.status, r.level, r.started_at "
                    "FROM run r WHERE r.adapter_code_snapshot = ? AND r.status = 'completed' "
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
                    for code in _order:
                        m = _m.get(code)
                        if m is not None and isinstance(m["value"], (int, float)):
                            _label_parts.append(
                                f"{_name[code]}{round(m['value'], 2)}"
                                + ({"red": "红", "yellow": "黄", "green": "绿"}.get(m["status_light"], ""))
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
                    })
                db.close()
            except Exception:
                pass
        return env

    @app.get("/api/v1/environment")
    def environment_view() -> dict:
        return {"code": 0, "data": _build_environment()}

    @app.get("/api/v1/health")
    def health() -> dict:
        current = _current_capabilities()
        return {"code": 0, "status": "ok", "version": __version__,
                "service": "formal-management", "profile": args.profile,
                "live_ready": bool(current["ready"]),
                "missing_capabilities": current["missing"]}

    @app.get("/api/v1/capabilities")
    def capabilities_view() -> dict:
        return {"code": 0, "data": _current_capabilities()}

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
