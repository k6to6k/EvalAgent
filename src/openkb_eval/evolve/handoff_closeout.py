"""阶段四：在交接库上把「已入队提案」推进到闭环归档。

链路（全部复用既有生命周期与验证服务，不新造状态机）：

1. **会签**：``ProposalLifecycleService.record_approval`` → 写 ``change_approval``
   与 ``proposal_lifecycle_event``（APPROVAL）。
2. **实施**：``register_implementation_request`` + ``refresh_implementation``（IMPLEMENTATION）。
3. **观察**：锁定验证计划、登记观察窗口、逐周期回填（VERIFICATION）。
4. **归档**：``record_verdict`` 产出 ``evolution_archive``（``gain_confirmed`` / ``falsified``）。

边界：本模块只做**确定性推进**，不调用模型、不伪造回执。缺少回执查询或观察周期未结束时
直接抛错——归档只收真正闭环的循环，证据不足的提案留在 ``change_request``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from openkb_eval.agent_core.models import ProposalStatus
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ImplementationReceipt,
    ProposalLifecycleError,
    ProposalLifecycleService,
    RollbackRequest,
    RollbackReceipt,
)
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import VerificationRequest


@dataclass(frozen=True)
class PendingProposal:
    """待处理的正式提案摘要。"""

    proposal_ref: str
    status: str
    risk_level: str
    required_approvals: int
    current_approvals: int
    title: str


class HandoffCloseout:
    """把交接库里的提案推进到归档；每一步都是显式动作，便于人工/调度器驱动。"""

    def __init__(
        self,
        connection: Any,
        *,
        approval_role: Callable[[str, Any], str | None],
        authorize_executor: Callable[[str, Any], bool] | None = None,
        authorize_verification: Callable[[str, Any], bool] | None = None,
        authorize_judgment: Callable[[str, Any], bool] | None = None,
        authorize_rollback: Callable[[str, Any, Any], bool] | None = None,
        authorize_rollback_request: Callable[[Any, Any], bool] | None = None,
        lookup_receipt: Callable[[Any], ImplementationReceipt | None] | None = None,
        read_baseline: Callable[[Any, Any], Any] | None = None,
        submit_retest: Callable[[VerificationRequest], str | None] | None = None,
        lookup_retest: Callable[[VerificationRequest], Any] | None = None,
        required_signatures: int | None = None,
    ) -> None:
        self.connection = connection
        self.store = FormalProposalStore(
            connection, required_signatures=required_signatures,
        )
        self._authorize_executor = authorize_executor or (lambda _actor, _sub: True)
        self.lifecycle = ProposalLifecycleService(
            self.store,
            approval_role=approval_role,
            authorize_executor=self._authorize_executor,
            authorize_rollback=authorize_rollback or (lambda _a, _s, _r: True),
            authorize_rollback_request=authorize_rollback_request or (lambda _r, _s: True),
            lookup_receipt=lookup_receipt,
            required_signatures=required_signatures,
        )
        self.verification = ProposalVerificationService(
            self.store,
            authorize_verification=authorize_verification or (lambda _a, _s: True),
            authorize_judgment=authorize_judgment or (lambda _a, _s: True),
            read_baseline=read_baseline,
            submit_retest=submit_retest,
            lookup_retest=lookup_retest,
        )

    # -- 读取 ---------------------------------------------------------------

    def pending(self) -> list[PendingProposal]:
        """列出待审批与部分会签的提案，供调度器/页面驱动。"""
        rows = self.connection.execute(
            """SELECT q.proposal_ref, c.status, c.risk_level, c.required_approvals,
                      c.current_approvals, c.title
               FROM handoff_proposal_queue q JOIN change_request c ON c.id = q.proposal_id
               WHERE c.status IN ('pending','partially_approved') ORDER BY q.occurred_at"""
        ).fetchall()
        return [
            PendingProposal(ref, status, risk, int(required), int(current), title)
            for ref, status, risk, required, current, title in rows
        ]

    def history(self, proposal_ref: str) -> list[dict[str, Any]]:
        """按发生顺序回读生命周期事件（含审批人、前/后状态）。"""
        rows = self.connection.execute(
            """SELECT e.event_type, e.actor, e.occurred_at, e.prior_status, e.resulting_status
               FROM proposal_lifecycle_event e
               JOIN handoff_proposal_queue q ON q.proposal_id = e.proposal_id
               WHERE q.proposal_ref = ? ORDER BY e.id""",
            (proposal_ref,),
        ).fetchall()
        return [
            {
                "event_type": kind, "actor": actor, "occurred_at": at,
                "prior_status": prior, "resulting_status": resulting,
            }
            for kind, actor, at, prior, resulting in rows
        ]

    def archive(self, proposal_ref: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """SELECT a.verdict, a.improvement_path, a.observation_start, a.observation_end,
                      a.rollback_at, a.closed_at
               FROM evolution_archive a JOIN handoff_proposal_queue q ON q.proposal_id = a.proposal_id
               WHERE q.proposal_ref = ?""",
            (proposal_ref,),
        ).fetchone()
        if row is None:
            return None
        return {
            "verdict": row[0], "improvement_path": row[1],
            "observation_start": row[2], "observation_end": row[3],
            "rollback_at": row[4], "closed_at": row[5],
        }

    # -- 推进 ---------------------------------------------------------------

    def approve(
        self, proposal_ref: str, approvals: Sequence[tuple[str, ApprovalDecision, str | None]],
    ) -> str:
        """按顺序登记会签；返回最终提案状态（标准库口径）。全部成功才返回。"""
        if not approvals:
            raise ValueError("至少需要一条审批决定")
        record = None
        for actor, decision, reason in approvals:
            record = self.lifecycle.record_approval(
                proposal_ref, actor_id=actor, decision=decision, reason=reason,
            ).record
        assert record is not None
        return record.standard_status

    def implement(
        self, proposal_ref: str, *, actor_id: str, request_id: str,
    ) -> ImplementationReceipt:
        """登记实施请求并回填回执；回执由调用方注入的查询给出，缺失即失败。"""
        self.lifecycle.register_implementation_request(
            proposal_ref, actor_id=actor_id, request_id=request_id,
        )
        result = self.lifecycle.refresh_implementation(
            proposal_ref, actor_id=actor_id, request_id=request_id,
        )
        detail = result.event.detail or {}
        if detail.get("status") != "APPLIED":
            raise ProposalLifecycleError(
                "IMPLEMENTATION_NOT_APPLIED", f"实施回执未生效：{detail.get('status')}",
            )
        return ImplementationReceipt.model_validate(detail["receipt"])

    def open_observation(
        self,
        proposal_ref: str,
        *,
        actor_id: str,
        baseline_task_id: str,
        baseline_batch_id: str,
        metric_ids: Sequence[str],
        cycles: Sequence[tuple[datetime, datetime]],
        start_at: datetime | None = None,
    ) -> None:
        """锁定验证计划并登记观察窗口；``cycles`` 为 ``(开始, 结束)`` 序列。"""
        self.retest_plan(
            proposal_ref, actor_id=actor_id, baseline_task_id=baseline_task_id,
            baseline_batch_id=baseline_batch_id, metric_ids=metric_ids,
        )
        from openkb_eval.evolve.verification_metric import VerificationCycle

        windows = [
            VerificationCycle(
                cycle_id=f"observation-{index}", starts_at=starts, ends_at=ends,
            )
            for index, (starts, ends) in enumerate(cycles, start=1)
        ]
        self.verification.start_verification(proposal_ref, actor_id=actor_id, cycles=windows)

    def retest_plan(
        self, proposal_ref: str, *, actor_id: str,
        baseline_task_id: str, baseline_batch_id: str, metric_ids: Sequence[str],
    ) -> None:
        self.verification.freeze_plan(
            proposal_ref, actor_id=actor_id, baseline_task_id=baseline_task_id,
            baseline_batch_id=baseline_batch_id, metric_ids=list(metric_ids),
        )

    def collect_cycle(
        self, proposal_ref: str, *, actor_id: str, cycle_id: str,
    ) -> None:
        """为一个观察周期发起并回填复测（需注入 ``submit_retest`` / ``lookup_retest``）。"""
        self.verification.request_retest(proposal_ref, actor_id=actor_id, cycle_id=cycle_id)
        self.verification.refresh_retest(proposal_ref, actor_id=actor_id, cycle_id=cycle_id)

    def close(
        self, proposal_ref: str, *, actor_id: str, verdict: ProposalStatus, reason: str,
    ) -> dict[str, Any] | None:
        """写出收益判定并回读归档；``CONFIRMED`` / ``EXPIRED`` 才会落 ``evolution_archive``。"""
        if verdict not in (ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED):
            raise ValueError("收益判定只能是 CONFIRMED 或 EXPIRED")
        self.verification.record_verdict(
            proposal_ref, actor_id=actor_id, verdict=verdict, reason=reason,
        )
        return self.archive(proposal_ref)

    def rollback(
        self, proposal_ref: str, *, actor_id: str, request_id: str,
        authorization_ref: str, reason: str,
        execute: Callable[[RollbackRequest], RollbackReceipt],
    ) -> dict[str, Any] | None:
        """撤销并回填回执；归档里的 ``rollback_at`` 由生命周期服务同步更新。"""
        registered = self.lifecycle.register_rollback_request(
            proposal_ref, actor_id=actor_id, request_id=request_id,
            authorization_ref=authorization_ref, reason=reason,
        )
        request = RollbackRequest(**registered.event.detail["request"])
        receipt = execute(request)
        # 回执本身不带 proposal_ref；用请求与回执的执行标识互校，避免串单。
        if (
            receipt.request_id not in (None, request_id)
            or receipt.executor_id != request.executor_id
            or receipt.target_component != request.target_component
        ):
            raise ValueError("撤销回执与请求不一致")
        self.lifecycle.record_rollback(proposal_ref, actor_id=actor_id, receipt=receipt)
        return self.archive(proposal_ref)


def default_cycles(count: int, *, start: datetime, period: timedelta) -> list[tuple[datetime, datetime]]:
    """按固定周期生成观察窗口；只用于演示与测试，正式运行由调度器给定。"""
    if count < 1 or period <= timedelta():
        raise ValueError("观察周期数与长度必须为正")
    return [
        (start + period * (index - 1), start + period * index)
        for index in range(1, count + 1)
    ]


__all__ = ["HandoffCloseout", "PendingProposal", "default_cycles"]
