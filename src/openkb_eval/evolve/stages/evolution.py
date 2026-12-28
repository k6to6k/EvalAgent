"""进化阶段接收归因提案，校验后写入待人工审批的提案和入队事件。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import asdict, dataclass

from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    ApprovalMode,
    AttributionStatus,
    ChangeProposal,
    Executor,
    ProposalType,
    RollbackStatus,
    StageName,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.context_builder import build_evidence_index, build_history_incident_refs
from openkb_eval.evolve.proposal_store import (
    InMemoryProposalStore,
    ProposalPersistenceError,
    ProposalStore,
    ProposalSubmission,
)
from openkb_eval.evolve.risk_policy import evaluate
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.validator import AttributionValidator


@dataclass
class EvolutionDecision:
    """本次阶段对一张提案的处置。"""

    proposal_id: str
    from_status: str
    to_status: str
    event_type: str
    note: str


class EvolutionStage:
    """v3.2 §6.2 的确定性校验及入队。"""

    name = StageName.EVOLVING
    executor = Executor.HITL
    AUTO_APPROVAL_SUPPORTED = False

    def __init__(
        self,
        store: ProposalStore | None = None,
        *,
        authorized_targets: Collection[tuple[str, ProposalType, str]] | None = None,
        target_state: Mapping[str, Any] | None = None,
        state_meta: Mapping[str, Any] | None = None,
    ) -> None:
        self.store = store if store is not None else InMemoryProposalStore()
        # 由调用方从可信配置提供 (被测系统, 提案类型, 目标组件)。
        self.authorized_targets = (
            frozenset(authorized_targets) if authorized_targets is not None else None
        )
        # G3 阶段间闭环：归因与进化共享同一份真实配置状态（before 校验一致）。
        self.target_state = dict(target_state) if target_state is not None else None
        self.state_meta = dict(state_meta) if state_meta is not None else None

    def run(self, ctx: RunContext) -> StageOutcome:
        ctx.queued_proposals = []
        ctx.proposal_statuses = {}
        ctx.proposal_refs = {}
        output = ctx.attribution_output
        if output is None:
            return StageOutcome(
                stage=self.name,
                status="ABORTED",
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少归因产物",
            )
        attribution = output.attribution
        if (
            attribution.status is not AttributionStatus.SUFFICIENT_EVIDENCE
            or attribution.needs_further_probe
        ):
            return StageOutcome(
                stage=self.name,
                status="INSUFFICIENT_EVIDENCE",
                terminal_state=AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
                message="归因尚未满足提案交接条件",
            )
        if not output.change_proposals:
            return StageOutcome(
                stage=self.name,
                status="NO_PROPOSAL",
                terminal_state=AgentRunTerminalState.COMPLETED,
                message="归因完成，本轮没有待送审的提案",
                extra={"decisions": [], "rejected": []},
            )

        incident, report = ctx.incident, ctx.action_report
        if (
            incident is None or report is None
            or not ctx.run_id.strip() or not ctx.target_id.strip()
            or not report.recipe_id.strip() or type(ctx.round) is not int or ctx.round < 1
        ):
            return StageOutcome(
                stage=self.name,
                status="ABORTED",
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少有效的运行、轮次、事件或行动结果",
            )

        # A2-1-05：跨轮证据引用 —— 用跨轮索引（当前轮 EV-xx + 历史轮 r{round}-EV-xx）。
        # 同轮重复 ID 仍视为歧义（evidence_counts 只统计当前轮），不可用于回指。
        cross_round_index = build_evidence_index(ctx)
        evidence_counts = Counter(item.evidence_id for item in report.evidence)
        evidence = {
            ref_id: item for ref_id, item in cross_round_index.items()
            if item.locator.strip()
            and (
                ctx.is_mock
                or (not item.is_mock and not item.locator.lower().startswith(("mock://", "placeholder://")))
            )
            and not (
                # 当前轮 ID 若同轮重复 → 歧义，剔除（历史轮带前缀不受影响）
                ref_id in evidence_counts and evidence_counts[ref_id] != 1
            )
        }
        validator = AttributionValidator(
            report, target_state=self.target_state, evidence_index=evidence,
        )
        handoff_errors = validator.validate_attribution(attribution).errors
        history_refs = build_history_incident_refs(ctx)
        if incident.target_id != ctx.target_id or attribution.incident_ref != incident.incident_id:
            handoff_errors.append("归因、事件和被测系统引用不一致")
        if not attribution.attribution_id.strip() or attribution.root_cause_class is None:
            handoff_errors.append("归因缺少 attribution_id 或 root_cause_class")
        if ctx.recipe is not None and (
            ctx.recipe.recipe_id != report.recipe_id or ctx.recipe.incident_ref != incident.incident_id
        ):
            handoff_errors.append("行动结果和计划引用不一致")
        for entry in attribution.evidence_chain:
            actual = evidence.get(entry.evidence_id)
            if actual is None or actual.source != entry.source or actual.locator != entry.locator:
                handoff_errors.append("归因 evidence_chain 无法回指本轮行动的证据")
                break
            # A2-1 收尾：跨轮历史证据（r{round}-EV-xx）所属轮次必须与当前事件同一 incident。
            if entry.evidence_id.startswith("r"):
                round_token = entry.evidence_id[1:].split("-", 1)[0]
                try:
                    ref_round = int(round_token)
                except ValueError:
                    handoff_errors.append("证据引用无法解析轮次")
                    break
                ref = history_refs.get(ref_round)
                if ref is not None and ref != incident.incident_id:
                    handoff_errors.append("历史证据所属轮次与当前事件不一致")
                    break

        decisions: list[EvolutionDecision] = []
        rejected: list[dict[str, str]] = []
        submissions: list[ProposalSubmission] = []

        def reject(proposal: ChangeProposal, code: str, reasons: list[str]) -> None:
            note = "，".join(reasons)
            rejected.append({"proposal_id": proposal.proposal_id, "code": code, "reasons": note})
            decisions.append(EvolutionDecision(
                proposal.proposal_id, proposal.status.value, "NOT_QUEUED", "VALIDATION", note,
            ))

        proposal_counts = Counter(proposal.proposal_id for proposal in output.change_proposals)
        for proposal in output.change_proposals:
            if proposal_counts[proposal.proposal_id] > 1:
                reject(proposal, "DUPLICATE_PROPOSAL_ID", ["本轮 proposal_id 重复"])
                continue

            errors = [*handoff_errors, *validator.validate_proposal(proposal).errors]
            if proposal.incident_ref != incident.incident_id:
                errors.append("incident_ref 与本轮事件不一致")
            if proposal.attribution_ref != attribution.attribution_id:
                errors.append("attribution_ref 与本轮归因不一致")
            if any(evidence_id not in evidence for evidence_id in proposal.evidence_chain):
                errors.append("提案 evidence_chain 含缺失、歧义或不可用的证据引用")
            if proposal.approval_mode is not ApprovalMode.MANUAL:
                errors.append("approval_mode 当前只接受 MANUAL")
            if proposal.lifecycle_event_refs or proposal.rollback_status is not RollbackStatus.NOT_REQUIRED:
                errors.append("新提案不得预填生命周期事件或回滚操作状态")
            target = (ctx.target_id, proposal.proposal_type, proposal.target_component)
            if self.authorized_targets is None:
                authorized = ctx.is_mock
            else:
                authorized = target in self.authorized_targets
            if not authorized:
                errors.append("target_component 未获得当前被测系统和提案类型的授权")
            if errors:
                reject(proposal, "PROPOSAL_INVALID", errors)
                continue

            submissions.append(ProposalSubmission(
                run_id=ctx.run_id,
                round=ctx.round,
                target_id=ctx.target_id,
                recipe_id=report.recipe_id,
                is_mock=ctx.is_mock,
                proposal=proposal,
                evidence=tuple(
                    evidence[evidence_id].model_copy(update={"summary": "", "supports": ""})
                    for evidence_id in proposal.evidence_chain
                ),
            ))

        receipts: list[dict[str, str | bool]] = []
        try:
            if submissions and not ctx.is_mock and not self.store.durable:
                raise ProposalPersistenceError("真实提案需要持久化存储")
            queued_results = self.store.enqueue(submissions) if submissions else []
        except ProposalPersistenceError as exc:
            ctx.add_note("evolution", str(exc), error_code="PROPOSAL_PERSISTENCE_FAILED")
            return StageOutcome(
                stage=self.name,
                status="PERSISTENCE_FAILED",
                terminal_state=AgentRunTerminalState.EXEC_FAILED,
                message=str(exc),
                extra={"decisions": [asdict(d) for d in decisions], "rejected": rejected},
            )
        for submission, result in zip(submissions, queued_results, strict=True):
            record = result.record
            if record is None:
                reject(submission.proposal, "PROPOSAL_CONFLICT", ["同一来源键已有不同的提案或证据绑定"])
                continue

            queued = record.proposal
            ctx.queued_proposals.append(queued)
            ctx.proposal_statuses[queued.proposal_id] = queued.status.value
            ctx.proposal_refs[queued.proposal_id] = record.proposal_ref
            receipts.append({
                "proposal_id": queued.proposal_id,
                "proposal_ref": record.proposal_ref,
                "event_ref": record.event.event_ref,
                "created": result.created,
            })
            evaluation = evaluate(submission.proposal)
            decisions.append(EvolutionDecision(
                queued.proposal_id, submission.proposal.status.value, queued.status.value,
                record.event.event_type if result.created else "REPLAYED",
                f"进入人工审批队列；风险={evaluation.effective.value}"
                f"（声明={evaluation.declared.value}，命中={evaluation.matched_rule}，"
                f"会签={evaluation.required_signatures}，策略={evaluation.policy_version}）"
                if result.created else "回读已入队的提案和事件",
            ))

        if rejected:
            code = (
                "PROPOSAL_CONFLICT"
                if any(item["code"] == "PROPOSAL_CONFLICT" for item in rejected)
                else "PROPOSAL_REJECTED"
            )
            ctx.add_note("evolution", f"{len(rejected)} 张提案未入队", error_code=code)
        queued_count = len(ctx.queued_proposals)
        return StageOutcome(
            stage=self.name,
            status="QUEUED" if queued_count else "NO_PROPOSAL_QUEUED",
            terminal_state=None if queued_count else AgentRunTerminalState.COMPLETED,
            message=f"接收或回读 {queued_count} 张已入队提案，{len(rejected)} 张未入队",
            extra={
                "decisions": [asdict(d) for d in decisions],
                "rejected": rejected,
                "proposals": [proposal.model_dump(mode="json") for proposal in ctx.queued_proposals],
                "receipts": receipts,
                "durable": self.store.durable,
            },
        )


__all__ = ["EvolutionDecision", "EvolutionStage"]
