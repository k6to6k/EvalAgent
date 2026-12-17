"""⑤ 进化阶段（Evolution / HITL）。

依据 v3.0 §6：
- **本阶段不调用 LLM**，不生成或改写提案（§6 开头、§1.1.1）——``llm_calls`` 必须恒为 0。
- 只做确定性动作：提案完整性校验 → 入审批队列（``PENDING``）→ 记录生命周期事件引用。
- **未经授权不得实施变更**；没有正式执行接口时只能记录「等待外部实施」（§6.4）。
- 提案生成 ≠ 审批通过 ≠ 变更生效 ≠ 收益成立（§6.4）；本阶段绝不推进到 ``APPLIED`` 之后。
- 只有最终「收益成立 / 已证伪」的闭环才能进进化档案（§6.6.1）——本轮不触达，故不写档案。

写入边界：本阶段**不修改** ``ctx.attribution_output``（归因阶段的产物），通过的提案写到
``ctx.queued_proposals``，保留「原始提案 vs 入队后提案」的可对比性。

本轮实现范围：校验 + 入队 + 状态留痕；审批人、变更执行接口、复测均由后续阶段接入。
"""

from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.core.models import (
    AgentRunTerminalState,
    AttributionOutput,
    ChangeProposal,
    Executor,
    ProposalStatus,
    RollbackStatus,
    StageName,
)
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.validator import AttributionValidator


@dataclass
class EvolutionDecision:
    """本阶段对每张提案的处置记录（对应 §8.3.2 ``proposal_lifecycle_event`` 的追加式语义）。"""

    proposal_id: str
    from_status: str
    to_status: str
    event_type: str
    note: str


class EvolutionStage:
    """进化阶段（确定性流程 + 人工审批占位）。"""

    name = StageName.EVOLVING
    executor = Executor.HITL

    #: 是否允许低风险提案自动放行（v3.0 D-02 未确认）。
    #: 框架期固定为 ``False`` 且**没有开关**：任何提案都只进入待审批队列，
    #: 等 D-02 决策后再改为可配置项。
    AUTO_APPROVAL_SUPPORTED = False

    def run(self, ctx: RunContext) -> StageOutcome:
        output: AttributionOutput | None = ctx.attribution_output
        if output is None:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.ABORTED.value,
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少归因产物，进化阶段不启动",
            )

        report = ctx.action_report
        if report is None:  # pragma: no cover - 主控保证顺序
            raise RuntimeError("进化阶段要求行动结果已存在")

        validator = AttributionValidator(report)
        decisions: list[EvolutionDecision] = []
        accepted: list[ChangeProposal] = []
        rejected: list[dict[str, str]] = []

        for proposal in output.change_proposals:
            outcome = validator.validate_proposal(proposal)
            if not outcome.ok:
                # §6.2：校验失败记录失败字段与原因，不进入审批队列
                rejected.append(
                    {"proposal_id": proposal.proposal_id, "reasons": "; ".join(outcome.errors)}
                )
                decisions.append(
                    EvolutionDecision(
                        proposal_id=proposal.proposal_id,
                        from_status=proposal.status.value,
                        to_status="NOT_QUEUED",
                        event_type="VALIDATION",
                        note="; ".join(outcome.errors),
                    )
                )
                continue

            # 强制停在 PENDING：不自动审批、不执行、不宣称收益（§6.4）
            queued = proposal.model_copy(
                update={
                    "status": ProposalStatus.PENDING,
                    "rollback_status": RollbackStatus.PENDING
                    if proposal.risk_level.value == "HIGH"
                    else RollbackStatus.NOT_REQUIRED,
                    "lifecycle_event_refs": [
                        *proposal.lifecycle_event_refs,
                        f"EVT-{proposal.proposal_id}-queued-{utcnow().isoformat()}",
                    ],
                }
            )
            accepted.append(queued)
            ctx.proposal_statuses[proposal.proposal_id] = queued.status.value
            decisions.append(
                EvolutionDecision(
                    proposal_id=proposal.proposal_id,
                    from_status=proposal.status.value,
                    to_status=queued.status.value,
                    event_type="QUEUED_FOR_APPROVAL",
                    note="进入人工审批队列，未执行任何变更",
                )
            )

        ctx.queued_proposals = accepted

        if not accepted:
            ctx.add_note(
                "evolution",
                "全部提案未通过校验，未进入审批队列",
                error_code="PROPOSAL_REJECTED",
                rejected=rejected,
            )
            return StageOutcome(
                stage=self.name,
                status="NO_PROPOSAL_QUEUED",
                terminal_state=AgentRunTerminalState.COMPLETED,
                message=f"{len(rejected)} 张提案未通过校验，未进入审批队列",
                llm_calls=0,
                extra={
                    "decisions": [d.__dict__ for d in decisions],
                    "rejected": rejected,
                },
            )

        return StageOutcome(
            stage=self.name,
            status="QUEUED",
            message=(
                f"{len(accepted)} 张提案已进入待审批队列（PENDING），未执行任何变更、未判定收益"
            ),
            llm_calls=0,
            extra={
                "decisions": [d.__dict__ for d in decisions],
                "rejected": rejected,
                "proposals": [p.model_dump(mode="json") for p in accepted],
            },
        )


__all__ = ["EvolutionDecision", "EvolutionStage"]
