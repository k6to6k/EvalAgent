"""显式 ``required_signatures`` 配置在生命周期服务上的落地（高风险双签、角色互异）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.models import ProposalStatus
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ProposalLifecycleError,
    ProposalLifecycleService,
)
from openkb_eval.evolve.proposal_store import SqliteProposalStore

# 复用现有流水线夹具构造一份待审批提案，避免手写 ProposalSubmission 的十余个字段。


def _queued_proposal(tmp_path: Path):
    """跑一次 Mock 闭环并落盘，返回 (store, proposal_ref)。"""
    from openkb_eval.evolve.demo import run_demo

    db = tmp_path / "run.db"
    run_demo(run_id="RUN-DUAL-1", run_db=db, settings=_roster_settings(), mock=True)
    store = SqliteProposalStore(db)
    records = store.list_for_run("RUN-DUAL-1")
    assert records, "演示运行应产出至少一条待审批提案"
    return store, records[0].proposal_ref


def _roster_settings():
    from openkb_eval.agent_core.agent_settings import AgentSettings, Approver, EvolutionSettings

    return AgentSettings(
        evolution=EvolutionSettings(
            approvers=(Approver("reviewer_a", "quality"), Approver("reviewer_b", "ops"))
        )
    )


def _roster():
    from openkb_eval.evolve.approval_guard import ApprovalRoster
    from openkb_eval.agent_core.agent_settings import AgentSettings, Approver, EvolutionSettings

    return ApprovalRoster.from_settings(
        AgentSettings(
            evolution=EvolutionSettings(
                approvers=(Approver("reviewer_a", "quality"), Approver("reviewer_b", "ops"))
            )
        )
    )


def test_explicit_two_signatures_forces_co_sign(tmp_path: Path) -> None:
    """显式 ``required_signatures=2`` 时，即使中风险也需两人会签。"""
    store, ref = _queued_proposal(tmp_path)
    try:
        roster = _roster()
        service = ProposalLifecycleService(
            store, approval_role=roster.role_of, required_signatures=2
        )
        first = service.record_approval(
            ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE
        )
        assert first.record.status is ProposalStatus.PENDING
        second = service.record_approval(
            ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE
        )
        assert second.record.status is ProposalStatus.APPROVED
    finally:
        store.close()


def test_same_role_cannot_co_sign(tmp_path: Path) -> None:
    store, ref = _queued_proposal(tmp_path)
    try:
        roster = _roster()
        service = ProposalLifecycleService(
            store, approval_role=roster.role_of, required_signatures=2
        )
        service.record_approval(ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE)

        class SameRole:
            def __call__(self, actor_id: str, _submission=None) -> str | None:
                return "quality" if actor_id == "reviewer_b" else roster.role_of(actor_id)

        conflicting = ProposalLifecycleService(
            store, approval_role=SameRole(), required_signatures=2
        )
        with pytest.raises(ProposalLifecycleError) as exc:
            conflicting.record_approval(
                ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE
            )
        assert exc.value.error_code == "APPROVAL_ROLE_CONFLICT"
    finally:
        store.close()


def test_outsider_cannot_approve(tmp_path: Path) -> None:
    store, ref = _queued_proposal(tmp_path)
    try:
        service = ProposalLifecycleService(store, approval_role=_roster().role_of)
        with pytest.raises(ProposalLifecycleError) as exc:
            service.record_approval(ref, actor_id="intruder", decision=ApprovalDecision.APPROVE)
        assert exc.value.error_code == "APPROVAL_FORBIDDEN"
    finally:
        store.close()


def test_invalid_required_signatures_rejected(tmp_path: Path) -> None:
    store, _ = _queued_proposal(tmp_path)
    try:
        with pytest.raises(ProposalLifecycleError):
            ProposalLifecycleService(store, required_signatures=0)
    finally:
        store.close()
