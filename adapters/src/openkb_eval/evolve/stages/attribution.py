"""④ 归因阶段（Attribution）。

依据 v3.0 §5：
- 输入：指标结果、取证证据、变更记录；归因分析者**不直接调用工具**（§5.2.1）。
- 输出：``Attribution`` + ``ChangeProposal[]``（0–N 张），二者同属本阶段产物（§5.1、§8.1.4）。
- 证据不足且仍有合理补查方向时，输出 ``INSUFFICIENT_EVIDENCE`` 并给出补查目标
  ``proposed_checks``（§5.3.2）。
- 确定性校验：根因类别、证据非空、证据 ID 可回查、事实与假设分离。
- LLM 失败 / 预算耗尽：保留行动阶段证据，不得伪造根因或提案（§5.6）。

本轮实现：Mock LLM 返回预置归因 → Parser → AttributionValidator →
证据不足时以 ``INSUFFICIENT_EVIDENCE`` 结束，证据充分时进入进化阶段。
"""

from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.core.errors import LLMBudgetExceeded, LLMOutputInvalid
from openkb_eval.core.models import (
    AgentRunTerminalState,
    AttributionStatus,
    Executor,
    StageName,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.mock_client import TASK_ATTRIBUTE_INCIDENT
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.validator import AttributionValidator, parse_attribution_output

ATTRIBUTION_PROMPT = (
    "你是 OpenKB-Eval 的归因分析者。只能使用本次运行提供的证据，"
    "区分事实、假设、反证与缺失证据；根因只能取 DATA / RETRIEVAL / EXTRACTION / CONFIG_PROMPT；"
    "证据不足时输出 INSUFFICIENT_EVIDENCE 并给出可验证的 proposed_checks，不得编造证据或强行归因。"
)


@dataclass(frozen=True)
class AttributionInput:
    """归因阶段可见信息（§5.2.1）。

    刻意不提供：原始金标样本、被测系统内部数据库、工具调用能力。
    """

    change_log_summary: str = ""


class AttributionStage:
    """归因阶段（LLM 节点 + 确定性校验）。"""

    name = StageName.ATTRIBUTING
    executor = Executor.LLM

    def __init__(self, client: LLMClient, data: AttributionInput | None = None) -> None:
        self.client = client
        self.data = data or AttributionInput()

    def run(self, ctx: RunContext) -> StageOutcome:
        if ctx.action_report is None or ctx.incident is None:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.ABORTED.value,
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少行动结果或 Incident，归因阶段无法开始",
            )

        calls_before = ctx.budget.llm_calls
        evidence_lines = [
            f"{e.evidence_id}|{e.source.value}|{e.locator}|{e.supports}"
            for e in ctx.action_report.evidence
        ]
        request = LLMRequest(
            task=TASK_ATTRIBUTE_INCIDENT,
            messages=(
                LLMMessage(role="system", content=ATTRIBUTION_PROMPT),
                LLMMessage(
                    role="user",
                    content=(
                        f"Incident={ctx.incident.incident_id}; "
                        f"指标={ctx.incident.metric_ids}; "
                        f"证据={evidence_lines}; "
                        f"变更记录摘要={self.data.change_log_summary}"
                    ),
                ),
            ),
            schema_name="AttributionOutput",
            context_summary={
                "incident_ref": ctx.incident.incident_id,
                "evidence_ids": sorted(ctx.evidence_ids()),
            },
        )

        try:
            response = self.client.complete(request, ctx.budget)
        except LLMBudgetExceeded as exc:
            # 与规划阶段一致：阶段状态不再借用终态名，终态由主控统一裁决
            ctx.add_note("attribution", str(exc), error_code=exc.error_code)
            return StageOutcome(
                stage=self.name,
                status="BUDGET_EXCEEDED",
                terminal_state=AgentRunTerminalState.BUDGET_EXCEEDED,
                message=f"{exc.message}；归因不完整，已保留行动阶段证据",
                llm_calls=ctx.budget.llm_calls - calls_before,
            )

        try:
            output = parse_attribution_output(response.raw)
        except LLMOutputInvalid as exc:
            # 结构非法不向上抛：否则会被主控映射成 PLAN_FAILED，掩盖「已执行到归因阶段」的事实。
            ctx.add_note("attribution", str(exc), error_code=exc.error_code)
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                terminal_state=AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
                message="归因输出结构非法，本次诊断不形成结论与提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
            )
        validator = AttributionValidator(ctx.action_report)
        outcome = validator.validate_output(output)

        if not outcome.ok:
            ctx.add_note(
                "attribution",
                "归因或提案未通过确定性校验",
                error_code="ATTRIBUTION_INVALID",
                errors=outcome.errors,
            )
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                terminal_state=AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
                message=f"归因输出未通过校验: {'; '.join(outcome.errors)}",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"errors": outcome.errors},
            )

        ctx.attribution_output = output
        attribution = output.attribution

        # §5.3.2：证据不足且仍有补查方向 → 返回规划（本轮框架不实现多轮循环，明确记终态）
        if attribution.needs_further_probe:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                terminal_state=AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
                message=(
                    "证据不足且存在补查方向，框架期不执行多轮再规划；"
                    f"proposed_checks={attribution.proposed_checks}"
                ),
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
            )

        if attribution.status is not AttributionStatus.SUFFICIENT_EVIDENCE:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                terminal_state=AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
                message=f"归因状态为 {attribution.status.value}，本次诊断不形成提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
            )

        if not output.change_proposals:
            # §5.3.2：有归因结论但没有可执行改进方向时，允许 0 张提案正常结束
            return StageOutcome(
                stage=self.name,
                status="ATTRIBUTED_NO_PROPOSAL",
                terminal_state=AgentRunTerminalState.COMPLETED,
                message="归因完成但没有安全、明确、可执行的改进方案，不生成提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
            )

        root_cause = (
            attribution.root_cause_class.value if attribution.root_cause_class else "UNRESOLVED"
        )
        return StageOutcome(
            stage=self.name,
            status="ATTRIBUTED",
            message=(f"归因完成（{root_cause}），生成 {len(output.change_proposals)} 张待审批提案"),
            llm_calls=ctx.budget.llm_calls - calls_before,
            extra={"attribution": attribution.model_dump(mode="json")},
        )


__all__ = ["ATTRIBUTION_PROMPT", "AttributionInput", "AttributionStage"]
