"""把独立提案库里的真实运行提案投影到管理端（只读投影 + 生命周期写入口）。

真实联调运行时，EvalAgent 把提案写入独立运行库（``SqliteProposalStore``），
控制台库（v1.2 ``change_request``）里没有这些行。本模块在同一个管理服务里
挂一个只读投影：列表/详情直接读提案库，审批/撤销/复测仍通过
``ProposalLifecycleService`` 写回提案库，**不复制数据、不改对方表结构**。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import ProposalStatus, RiskLevel, RollbackStatus
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.management.common import ApiError, page, parse_pagination, require_object
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision, ProposalLifecycleError, ProposalLifecycleService
from openkb_eval.evolve.proposal_store import ProposalRecord, SqliteProposalStore
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import VerificationRequest

_TARGET_TYPES = {
    "target_data": "dataset",
    "retrieval_config": "config",
    "extraction_config": "config",
    "prompt_config": "prompt",
}
_RISK = {"HIGH": "high", "MEDIUM": "medium", "LOW": "low"}
_ROLLBACK = {
    "NOT_REQUIRED": "NOT_REQUIRED", "PENDING": "PENDING", "IN_PROGRESS": "PENDING",
    "SUCCEEDED": "ROLLED_BACK", "FAILED": "FAILED",
}
_ACTIONS = {
    "pending": ["approve", "reject"],
    "partially_approved": ["approve", "reject"],
    "approved": [],
    "APPLIED": ["revoke"],
    "VERIFYING": ["revoke"],
    "CONFIRMED": ["revoke"],
    "EXPIRED": ["revoke"],
}


class ProposalSource:
    """独立提案库的只读投影 + 生命周期写入口。"""

    def __init__(
        self,
        path: str | Path,
        *,
        roster: ApprovalRoster | None,
        retest_submitter: Callable[[VerificationRequest], str | None] | None = None,
        retest_lookup: Callable[[VerificationRequest], Any] | None = None,
        retest_baseline: Callable[[str, str], Any] | None = None,
        rollback_window: timedelta = timedelta(days=1),
    ) -> None:
        self.store = SqliteProposalStore(path)
        self.roster = roster
        self._submit_retest = retest_submitter
        self._window = rollback_window
        self.lifecycle = ProposalLifecycleService(
            self.store,
            approval_role=roster.role_of if roster is not None else None,
            authorize_rollback=lambda _actor, _submission, _receipt: True,
            authorize_rollback_request=lambda _request, _submission: True,
            # 会签人数交由 risk_policy 风险分级判定（不传固定双签门槛）。
        )
        self.verification = ProposalVerificationService(
            self.store, authorize_verification=lambda _actor, _submission: True,
            authorize_judgment=lambda _actor, _submission: True,
            read_baseline=retest_baseline,
            submit_retest=retest_submitter,
            lookup_retest=retest_lookup,
        )

    def close(self) -> None:
        connection = getattr(self.store, "_conn", None)
        if isinstance(connection, sqlite3.Connection):
            connection.close()

    @property
    def required_signatures(self) -> int:
        return self.lifecycle.required_signatures

    # -- 读 ---------------------------------------------------------------

    def get(self, code: str) -> ProposalRecord | None:
        return self.store.get(code)

    def list_all(self) -> tuple[ProposalRecord, ...]:
        return self.store.list_all()

    def item(self, record: ProposalRecord) -> dict[str, Any]:
        proposal = record.submission.proposal
        snapshot = record.risk_snapshot or {}
        approvals = sum(
            1 for event in record.history
            if event.event_type == "APPROVAL" and (event.detail or {}).get("decision") == "APPROVE"
        )
        effective = str(snapshot.get("effective") or proposal.risk_level.value).lower()
        required = max(
            self.required_signatures,
            int(snapshot.get("required_signatures") or 0),
            2 if proposal.risk_level is RiskLevel.HIGH or effective == "high" else 1,
        )
        status = record.standard_status
        allowed = ["retest"] if record.rollback_status is RollbackStatus.SUCCEEDED else _ACTIONS.get(status, [])
        return {
            "chg_id": record.proposal_ref,
            "risk_level": _RISK.get(effective, _RISK[proposal.risk_level.value]),
            "target_type": _TARGET_TYPES[proposal.proposal_type.value],
            "target_name": proposal.target_component,
            "title": proposal.proposal_id,
            "summary": proposal.rationale,
            "suggested_by": proposal.proposer,
            "created_at": record.event.occurred_at.isoformat(),
            "status": status,
            "required_approvals": required,
            "current_approvals": approvals,
            "rollback_status": _ROLLBACK[record.rollback_status.value],
            "allowed_actions": allowed,
            "review_requirement": {
                "required_count": required, "completed_count": approvals,
                "remaining_count": max(required - approvals, 0),
                "description": "高风险提案需两名不同角色会签" if required >= 2 else "需一名审批人批准",
            },
            # 供管理端列表按被测系统/运行周期筛选。
            "tested_system": record.submission.target_id,
            "cycle_id": record.submission.run_id,
        }

    def detail(self, record: ProposalRecord) -> dict[str, Any]:
        proposal = record.submission.proposal
        change = proposal.change_content.model_dump(mode="json")
        return {
            **self.item(record),
            "change": {"target": proposal.target_component, **(change if isinstance(change, dict)
                                                              else {"detail": str(change)})},
            "rationale": proposal.rationale,
            "expected_benefit": {"value": proposal.expected_gain, "disclaimer": None},
            "rollback_plan": proposal.rollback_plan,
            "reject_reason": next((
                (event.detail or {}).get("reason") for event in reversed(record.history)
                if event.event_type == "APPROVAL" and (event.detail or {}).get("decision") == "REJECT"
            ), None),
            "approvals": [
                {
                    "role": (event.detail or {}).get("role"),
                    "user": event.actor,
                    "status": "approved" if (event.detail or {}).get("decision") == "APPROVE" else "rejected",
                    "note": (event.detail or {}).get("reason"),
                    "decided_at": event.occurred_at.isoformat(),
                }
                for event in record.history if event.event_type == "APPROVAL"
            ],
            "actions": [
                {
                    "action": "revoke" if event.event_type == "ROLLBACK" else "retest",
                    "actor": event.actor,
                    "reason": (event.detail or {}).get("reason"),
                    "run_code": ((event.detail or {}).get("receipt") or {}).get("receipt_ref"),
                    "occurred_at": event.occurred_at.isoformat(),
                }
                for event in record.later_events
                if event.event_type == "ROLLBACK"
                or (event.event_type == "VERIFICATION" and (event.detail or {}).get("reason"))
            ],
            "verification": self._verification(record),
            "evidence_links": list(proposal.evidence_chain),
            "auto_approve_rule": None,
            "history": [
                {
                    "event_ref": event.event_ref, "event_type": event.event_type,
                    "actor": event.actor, "resulting_status": event.resulting_status,
                    "occurred_at": event.occurred_at.isoformat(),
                }
                for event in record.history
            ],
        }

    @staticmethod
    def _verification(record: ProposalRecord) -> dict[str, Any] | None:
        for event in reversed(record.later_events):
            if event.event_type != "VERIFICATION" or not event.detail:
                continue
            phase = event.detail.get("phase")
            if phase == "VERDICT":
                return {"phase": "VERDICT", "verdict": event.resulting_status,
                        "reason": event.detail.get("reason")}
            return {"phase": phase, "resulting_status": event.resulting_status,
                    "cycle_id": event.detail.get("cycle_id")}
        return None

    def list(self, args: Mapping[str, Any]) -> dict[str, Any]:
        limit, offset = parse_pagination(args)
        risk = args.get("risk_level") or None
        status = args.get("status") or None
        system = args.get("tested_system") or None
        cycle = args.get("cycle_id") or None
        cursor = args.get("cursor") or None
        if risk and risk not in {"high", "medium", "low"}:
            raise ApiError(1002, "risk_level 只能是 high / medium / low")
        items = [self.item(record) for record in self.list_all()]
        if risk:
            items = [item for item in items if item["risk_level"] == risk]
        if status:
            items = [item for item in items if item["status"] == status]
        if system:
            items = [item for item in items if item["tested_system"] == system]
        if cycle:
            items = [item for item in items if item["cycle_id"] == cycle]
        # 稳定游标：proposal_ref 升序，游标为上一页末项
        items.sort(key=lambda item: item["chg_id"])
        total = len(items)
        if cursor:
            items = [item for item in items if item["chg_id"] > str(cursor)]
            window = items[:limit + 1]
            has_more = len(window) > limit
            window = window[:limit]
            result = page(window, total=total, limit=limit, offset=0)
            result["has_more"] = has_more
            result["next_cursor"] = window[-1]["chg_id"] if has_more and window else None
        else:
            window = items[offset:offset + limit]
            result = page(window, total=total, limit=limit, offset=offset)
            result["has_more"] = offset + len(window) < total
            result["next_cursor"] = (
                window[-1]["chg_id"] if result["has_more"] and window else None
            )
        result["pending_count"] = sum(
            1 for item in [self.item(record) for record in self.list_all()]
            if item["status"] in ("pending", "partially_approved")
        )
        result["source"] = "proposal_db"
        return result

    # -- 写 ---------------------------------------------------------------

    def _record(self, code: str) -> ProposalRecord:
        record = self.store.get(code)
        if record is None:
            raise ApiError(2001, "变更单不存在")
        return record

    def decide(self, code: str, payload: Any, actor: str, decision: ApprovalDecision) -> dict[str, Any]:
        body = require_object(payload)
        note = body.get("reason" if decision is ApprovalDecision.REJECT else "note")
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            raise ApiError(1002, "审批备注或理由须为不超过 2000 字的字符串")
        if decision is ApprovalDecision.REJECT and not (note and note.strip()):
            raise ApiError(1002, "驳回理由必填")
        if self.roster is None or self.roster.role_of(actor) is None:
            raise ApiError(1004, "审批身份未获授权")
        if self._record(code).submission.proposal.proposer == actor:
            raise ApiError(1004, "提案人不可自审")
        try:
            result = self.lifecycle.record_approval(
                code, actor_id=actor, decision=decision, reason=note,
            )
        except ProposalLifecycleError as exc:
            status = {"APPROVAL_FORBIDDEN": 1004, "APPROVAL_ROLE_CONFLICT": 1004,
                      "APPROVAL_CONFLICT": 1042, "PROPOSAL_STATE_CONFLICT": 2021}.get(exc.error_code, 1002)
            raise ApiError(status, str(exc)) from exc
        return self.detail(result.record)

    def revoke(self, code: str, *, actor: str, reason: str, request_id: str,
               execute: Callable[[Any], str]) -> tuple[ProposalRecord, str]:
        from openkb_eval.evolve.proposal_lifecycle import _rollback_events

        registered = self.lifecycle.register_rollback_request(
            code, actor_id=actor, request_id=request_id,
            authorization_ref=f"change-request:{code}",
            reason=reason,
        )
        history = _rollback_events(registered.record, request_id)
        if history and history[-1].detail.get("rollback_status") == "SUCCEEDED":
            return self._record(code), "REPLAYED"
        run_code = execute(registered.event.detail["request"])
        from openkb_eval.evolve.proposal_lifecycle import RollbackReceipt

        request = registered.event.detail["request"]
        receipt = RollbackReceipt(
            implementation_event_ref=request["implementation_event_ref"],
            authorization_ref=request["authorization_ref"], receipt_ref=run_code,
            executor_id=actor, target_id=request["target_id"],
            target_component=request["target_component"], is_mock=request["is_mock"],
            status="SUCCEEDED", before_version=request["before_version"],
            after_version=request["restore_version"],
            executed_at=registered.event.occurred_at, request_id=request_id,
        )
        updated = self.lifecycle.record_rollback(code, actor_id=actor, receipt=receipt)
        state = "UNAVAILABLE"
        try:
            retest = self.verification.request_rollback_retest(
                code, actor_id=actor, rollback_ref=updated.event.event_ref,
                window=self._window, reason=reason,
            )
            state = "REQUESTED" if retest.task_id else "PENDING"
        except ProposalLifecycleError as exc:
            state = "PENDING" if exc.error_code in {
                "METRIC_SUBMISSION_UNAVAILABLE", "VERIFICATION_CYCLE_INVALID",
            } else "UNAVAILABLE"
        return updated.record, state

    def retest(self, code: str, *, actor: str, reason: str) -> tuple[ProposalRecord, str]:
        record = self._record(code)
        rollback = next((
            event for event in reversed(record.later_events)
            if event.event_type == "ROLLBACK" and event.detail
            and event.detail.get("rollback_status") == "SUCCEEDED"
        ), None)
        if rollback is None:
            raise ApiError(2043, "撤销尚未成功，不能复测")
        try:
            request = self.verification.request_rollback_retest(
                code, actor_id=actor, rollback_ref=rollback.event_ref,
                window=self._window, reason=reason,
            )
        except ProposalLifecycleError as exc:
            if exc.error_code == "METRIC_SUBMISSION_UNAVAILABLE":
                return self._record(code), "PENDING"
            raise ApiError(2021, str(exc)) from exc
        return self._record(code), "REQUESTED" if request.task_id else "PENDING"

    def list_for_run(self, run_id: str) -> Sequence[ProposalRecord]:
        return self.store.list_for_run(run_id)
