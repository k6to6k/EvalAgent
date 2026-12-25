"""Management projection of Agent proposals; authorization comes from the host."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.management.common import ApiError, page, parse_pagination, require_object, sqlite_json
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ProposalLifecycleError,
    ProposalLifecycleService,
    RollbackReceipt,
    RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalRecord
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import VerificationRequest

# The host checks target-specific authorization, admits one durable operation per key,
# and returns the real run code from its authorized rollback/retest dispatcher.
RollbackDispatcher = Callable[[str, str, str], str | None]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_ALLOWED_ACTIONS: dict[str, list[str]] = {
    'pending': ['approve', 'reject'],
    'partially_approved': ['approve', 'reject'],
    'approved': [],
    'APPLIED': ['revoke'],
    'VERIFYING': ['revoke'],
    'CONFIRMED': ['revoke'],
    'EXPIRED': ['revoke'],
}


def _allowed_actions(row: sqlite3.Row) -> list[str]:
    actions = list(_ALLOWED_ACTIONS.get(row['status'], []))
    if row['rollback_status'] == 'ROLLED_BACK':
        # 撤销已成功：只允许按原基线复测，不能重复撤销。
        return ['retest']
    return actions


def _item(row: sqlite3.Row) -> dict[str, Any]:
    required = int(row['required_approvals'])
    completed = int(row['current_approvals'])
    return {
        'chg_id': row['chg_code'], 'risk_level': row['risk_level'],
        'target_type': row['target_type'], 'target_name': row['target_name'], 'title': row['title'],
        'summary': row['reason'], 'suggested_by': row['suggested_by'], 'created_at': row['created_at'],
        'status': row['status'], 'required_approvals': required,
        'current_approvals': completed, 'rollback_status': row['rollback_status'],
        'allowed_actions': _allowed_actions(row),
        'review_requirement': {
            'required_count': required, 'completed_count': completed,
            'remaining_count': max(required - completed, 0),
            'description': '高风险提案需两名不同角色会签' if required >= 2 else '需一名审批人批准',
        },
    }


class ChangeRequests:
    def __init__(self, db: sqlite3.Connection, roster: ApprovalRoster | None,
                 *, payload_root: str | Path | None = None) -> None:
        self.db = db
        self.roster = roster
        self.payload_root = payload_root
        if roster is not None:
            roster.validate()

    # -- 提案生命周期（仅在提案库同库时启用） --------------------------------

    def proposal_store(self) -> FormalProposalStore | None:
        """返回提案生命周期存储；旧库没有正式提案表时返回 ``None``。"""
        has_tables = self.db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' "
            "AND name IN ('handoff_proposal_queue','handoff_proposal_draft')"
        ).fetchone()[0]
        return FormalProposalStore(self.db, payload_root=self.payload_root) if has_tables == 2 else None

    def proposal(self, code: str) -> ProposalRecord | None:
        store = self.proposal_store()
        return store.get(code) if store is not None else None

    def _lifecycle(self, store: FormalProposalStore) -> ProposalLifecycleService:
        return ProposalLifecycleService(
            store,
            approval_role=self.roster.role_of if self.roster is not None else None,
            authorize_rollback=lambda _actor, _submission, _receipt: True,
            authorize_rollback_request=lambda _request, _submission: True,
            # 会签人数交由 risk_policy 风险分级判定（高风险双签、中/低风险单签）。
        )

    def _verification(
        self, store: FormalProposalStore,
        submit_retest: Callable[[VerificationRequest], str | None] | None,
    ) -> ProposalVerificationService:
        return ProposalVerificationService(
            store, authorize_verification=lambda _actor, _submission: True,
            submit_retest=submit_retest,
        )

    def revoke_via_lifecycle(
        self, code: str, *, actor: str, request_id: str, authorization_ref: str,
        reason: str, execute: Callable[[RollbackRequest], str],
        submit_retest: Callable[[VerificationRequest], str | None] | None = None,
        window: Any = None,
    ) -> tuple[Any, str]:
        """按生命周期登记并执行撤销，成功后尝试登记复测。

        返回 ``(RollbackOutcome, retest_state)``；``retest_state`` 为
        ``REQUESTED``（已派发拿到任务号）、``PENDING``（未配置 Metric 入口）或
        ``UNAVAILABLE``（派发失败，可由宿主按原回执重放）。
        """
        store = self.proposal_store()
        if store is None:
            raise ApiError(2021, "缺少可核验的提案生命周期，不能撤销")
        lifecycle = self._lifecycle(store)
        registered = lifecycle.register_rollback_request(
            code, actor_id=actor, request_id=request_id,
            authorization_ref=authorization_ref, reason=reason,
        )
        from openkb_eval.evolve.proposal_lifecycle import _rollback_events

        history = _rollback_events(registered.record, request_id)
        request = RollbackRequest(**registered.event.detail["request"])
        if len(history) > 1 and history[-1].detail.get("rollback_status") == "SUCCEEDED":
            receipt = RollbackReceipt.model_validate(history[-1].detail["receipt"])
            run_code = str(receipt.receipt_ref)
        else:
            run_code = execute(request)
            receipt = RollbackReceipt(
                implementation_event_ref=request.implementation_event_ref,
                authorization_ref=request.authorization_ref,
                receipt_ref=run_code, executor_id=actor,
                target_id=request.target_id, target_component=request.target_component,
                is_mock=request.is_mock, status="SUCCEEDED",
                before_version=request.before_version, after_version=request.restore_version,
                executed_at=_utcnow(), request_id=request.request_id,
            )
            lifecycle.record_rollback(code, actor_id=actor, receipt=receipt)
        retest_state = "UNAVAILABLE"
        try:
            verification = self._verification(store, submit_retest)
            current = store.get(code)
            successful = next((
                event for event in reversed(current.later_events)
                if event.event_type == "ROLLBACK" and event.detail
                and event.detail.get("rollback_status") == "SUCCEEDED"
            ), None) if current is not None else None
            if successful is None:
                raise ProposalLifecycleError(
                    "ROLLBACK_RECEIPT_REQUIRED", "缺少成功撤销回执，无法登记自动复测",
                )
            result = verification.request_rollback_retest(
                code, actor_id=actor, rollback_ref=successful.event_ref,
                window=window or timedelta(days=1), reason=reason,
            )
            retest_state = "REQUESTED" if result.task_id else "PENDING"
        except ProposalLifecycleError as exc:
            retest_state = "PENDING" if exc.error_code == "METRIC_SUBMISSION_UNAVAILABLE" else "UNAVAILABLE"
        return registered, retest_state

    def retest_via_lifecycle(
        self, code: str, *, actor: str, reason: str,
        submit_retest: Callable[[VerificationRequest], str | None] | None = None,
        window: Any = None,
    ) -> tuple[VerificationRequest | None, str]:
        """按最近一次成功撤销登记复测。未配置 Metric 入口时返回 ``PENDING``。"""
        store = self.proposal_store()
        record = store.get(code) if store is not None else None
        if store is None or record is None:
            raise ApiError(2021, "缺少可核验的提案生命周期，不能复测")
        rollback = next((
            event for event in reversed(record.later_events)
            if event.event_type == "ROLLBACK" and event.detail
            and event.detail.get("rollback_status") == "SUCCEEDED"
        ), None)
        if rollback is None:
            raise ApiError(2043, "撤销尚未成功，不能复测")
        try:
            verification = self._verification(store, submit_retest)
            request = verification.request_rollback_retest(
                code, actor_id=actor, rollback_ref=rollback.event_ref,
                window=window or timedelta(days=1), reason=reason,
            )
            return request, "REQUESTED" if request.task_id else "PENDING"
        except ProposalLifecycleError as exc:
            if exc.error_code == "METRIC_SUBMISSION_UNAVAILABLE":
                return None, "PENDING"
            raise ApiError(2021, str(exc)) from exc

    def list(self, args: Mapping[str, Any]) -> dict[str, Any]:
        limit, offset = parse_pagination(args)
        risk, status = args.get('risk_level'), args.get('status')
        if risk and risk not in {'high', 'medium', 'low'}:
            raise ApiError(1002, 'risk_level 只能是 high / medium / low')
        # 按来源运行筛选（qjh 契约对齐）；参数缺省时与原行为一致。
        # tested_system 只在真实提案库投影中可用（见 management/proposals.py）。
        cycle = args.get('cycle_id') or None
        where = 'WHERE (? IS NULL OR risk_level = ?) AND (? IS NULL OR status = ?)'
        params = [risk or None, risk or None, status or None, status or None]
        if cycle:
            where += (" AND chg_code IN (SELECT q.proposal_ref FROM handoff_proposal_queue q "
                      "JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
                      "WHERE d.run_id = ?)")
            params.append(cycle)
        cursor = args.get('cursor') or None
        if cursor:
            # 稳定游标：按 chg_code 升序翻页，避免 offset 在并发写入时跳项。
            where += ' AND chg_code > ?'
            params.append(str(cursor))
            total = self.db.execute(
                f'SELECT count(*) FROM change_request {where.replace(" AND chg_code > ?", "")}',
                params[:-1],
            ).fetchone()[0]
            rows = self.db.execute(
                f'SELECT * FROM change_request {where} ORDER BY chg_code LIMIT ?',
                (*params, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            window = rows[:limit]
            result = page([_item(row) for row in window], total=total, limit=limit, offset=0)
            result['has_more'] = has_more
            result['next_cursor'] = window[-1]['chg_code'] if has_more and window else None
        else:
            total = self.db.execute(
                f'SELECT count(*) FROM change_request {where}', tuple(params),
            ).fetchone()[0]
            rows = self.db.execute(
                f'SELECT * FROM change_request {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
                (*params, limit, offset),
            )
            result = page([_item(row) for row in rows], total=total, limit=limit, offset=offset)
        result['pending_count'] = self.db.execute(
            "SELECT count(*) FROM change_request WHERE status IN ('pending','partially_approved')"
        ).fetchone()[0]
        return result

    def find(self, code: str) -> sqlite3.Row:
        row = self.db.execute('SELECT * FROM change_request WHERE chg_code = ?', (code,)).fetchone()
        if row is None:
            raise ApiError(2001, '变更单不存在')
        return row

    def detail(self, code: str) -> dict[str, Any]:
        row = self.find(code)
        approvals = self.db.execute(
            'SELECT approval_role AS role, approver AS user, approver_title, decision AS status, '
            'note, decided_at FROM change_approval WHERE change_request_id = ? ORDER BY id',
            (row['id'],),
        )
        change = sqlite_json(row['change_content'])
        links = sqlite_json(row['evidence_chain_json'])
        actions = self.db.execute(
            'SELECT action, actor, reason, run_code, occurred_at '
            'FROM management_change_action WHERE chg_code = ? ORDER BY id',
            (row['chg_code'],),
        )
        return {
            **_item(row),
            'change': {'target': row['target_name'], **(change if isinstance(change, dict)
                        else {'detail': row['change_content']})},
            'rationale': row['reason'],
            'expected_benefit': {'value': row['expected_benefit'], 'disclaimer': row['expected_disclaimer']},
            'rollback_plan': row['rollback_plan'], 'reject_reason': row['reject_reason'],
            'approvals': [dict(a) for a in approvals],
            'actions': [dict(a) for a in actions],
            'verification': self._verification(code),
            'evidence_links': [ref for ref in links if isinstance(ref, str)] if isinstance(links, list) else [],
            'auto_approve_rule': None,
        }

    def _verification(self, code: str) -> dict[str, Any] | None:
        """从最近一次撤销/复测动作提取验证摘要；无动作时返回 None。"""
        row = self.db.execute(
            'SELECT action, actor, reason, run_code, occurred_at FROM management_change_action '
            "WHERE chg_code = ? AND action = 'retest' ORDER BY id DESC LIMIT 1", (code,),
        ).fetchone()
        if row is None:
            return None
        return {
            'phase': 'REQUEST', 'reason': row['reason'], 'actor': row['actor'],
            'run_code': row['run_code'], 'requested_at': row['occurred_at'],
        }

    def record_action(
        self, code: str, *, action: str, actor: str, reason: str, run_code: str | None = None,
    ) -> None:
        """记录撤销/复测动作；同一变更单与动作的重复提交视为重放。"""
        if action not in {'revoke', 'retest'}:
            raise ApiError(1002, 'action 只能是 revoke 或 retest')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ApiError(1002, '原因必填，且不超过 2000 字')
        self.db.execute(
            'INSERT INTO management_change_action(chg_code, action, actor, reason, run_code, occurred_at) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (code, action, actor, reason.strip(), run_code, _utcnow().isoformat()),
        )

    def decide(self, code: str, payload: Any, actor: str, decision: ApprovalDecision) -> dict[str, Any]:
        body = require_object(payload)
        note = body.get('reason' if decision is ApprovalDecision.REJECT else 'note')
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            raise ApiError(1002, '审批备注或理由须为不超过 2000 字的字符串')
        if decision is ApprovalDecision.REJECT and not (note and note.strip()):
            raise ApiError(1002, '驳回理由必填')
        slot = body.get('approver_role')
        if slot is not None and slot not in ('first', 'second'):
            raise ApiError(1002, 'approver_role 只能是 first / second')
        if self.roster is None or self.roster.role_of(actor) is None:
            raise ApiError(1004, '审批身份未获授权')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.find(code)
            if row['status'] == 'rejected' and decision is ApprovalDecision.APPROVE:
                raise ApiError(2021, '已驳回的变更单不可批准')
            if (decision is ApprovalDecision.APPROVE
                    and row['status'] in ('approved', 'APPLIED', 'VERIFYING', 'CONFIRMED', 'EXPIRED')):
                self.db.rollback()
                return self.detail(code)
            if row['suggested_by'] == actor:
                raise ApiError(1004, '提案人不可自审')
            has_store = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='handoff_proposal_queue'"
            ).fetchone()
            store = FormalProposalStore(self.db, payload_root=self.payload_root) if has_store else None
            record = store.get(code) if store is not None else None
            if store is None or record is None:
                raise ApiError(2021, '缺少可核验的提案生命周期，不能审批')
            prior = [event for event in record.later_events if event.event_type == 'APPROVAL']
            if not any(event.actor == actor for event in prior):
                approved_prior = [event for event in prior
                                  if event.detail and event.detail.get('decision') == 'APPROVE']
                expected = 'second' if approved_prior else 'first'
                if row['status'] == 'approved' and decision is ApprovalDecision.APPROVE:
                    self.db.commit()
                    return self.detail(code)
                if decision is ApprovalDecision.APPROVE and slot is not None and slot != expected:
                    raise ApiError(1042, '审批顺序与当前状态不一致')
            # 会签人数已由入队时 risk_policy 风险分级写入 required_approvals，
            # 审批由 lifecycle 按同一分级口径推进，不再强制双签。
            lifecycle = ProposalLifecycleService(
                store, approval_role=self.roster.role_of,
            )
            lifecycle.record_approval(code, actor_id=actor, decision=decision, reason=note)
            result = self.detail(code)
            self.db.commit()
            return result
        except ProposalLifecycleError as exc:
            self.db.rollback()
            status = {'APPROVAL_FORBIDDEN': 1004, 'APPROVAL_ROLE_CONFLICT': 1004,
                      'APPROVAL_CONFLICT': 1042, 'PROPOSAL_STATE_CONFLICT': 2021}.get(exc.error_code, 1002)
            raise ApiError(status, str(exc)) from exc
        except BaseException:
            self.db.rollback()
            raise

    def rollback_target(self, loop_code: str) -> str:
        text = loop_code.removeprefix('#')
        loop = self.db.execute(
            'SELECT id FROM evolution_loop WHERE loop_code = ? OR CAST(id AS TEXT) = ?',
            (loop_code, text),
        ).fetchone()
        if loop is None:
            raise ApiError(2001, '进化循环不存在')
        rows = self.db.execute(
            'SELECT c.chg_code, c.rollback_plan, c.status FROM change_request c '
            'JOIN evolution_archive a ON a.loop_id = c.loop_id AND a.proposal_id = c.id '
            'WHERE a.loop_id = ?', (loop[0],),
        ).fetchall()
        if len(rows) != 1 or not rows[0]['rollback_plan'].strip():
            raise ApiError(2042, '该循环没有唯一且已归档的回滚方案')
        if rows[0]['status'] not in ('CONFIRMED', 'EXPIRED'):
            raise ApiError(2021, '提案尚未形成最终验证结论')
        return rows[0]['chg_code']
