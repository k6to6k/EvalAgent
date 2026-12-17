"""② 规划阶段（Planning）。

依据 v3.0 §3：
- LLM 生成 ``EvalRecipe``，**再由确定性校验器**判断合法性；LLM 不得直接调用探针（§3.1）。
- 校验项见 §3.5.1；可修正错误允许有限重试，硬性拒绝（越权、改正式指标等）直接终止（§3.5.2）。
- 计划修正重试与 LLM 调用预算**分别计数**（§3.6.2、§8.4.4）。
- 输出须与当前 ``Incident`` 绑定，且通过校验后才交给行动阶段（§本章闭环）。

本轮实现：Mock LLM 返回预置计划 → Parser → PlanValidator → 通过 / 受控纠正 / 终止。
"""

from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.core.errors import LLMBudgetExceeded, PlanValidationError
from openkb_eval.core.models import AgentRunTerminalState, Executor, StageName
from openkb_eval.core.registry import ToolRegistry
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.mock_client import TASK_PLAN_RECIPE
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.validator import PlanValidator, parse_recipe

PLANNING_PROMPT = (
    "你是 OpenKB-Eval 的规划者。根据当前 Incident、可用工具清单与能力约束，"
    "生成可执行的取证计划 EvalRecipe。只允许使用已注册工具与合法参数；"
    "每一步必须说明 purpose、expected_evidence 与 stop_condition。"
)


@dataclass(frozen=True)
class PlanningInput:
    """规划者可见的上下文（§3.2.1）。

    刻意不包含：金标原文、被测系统数据库连接、API 密钥、其他 target 的水位。
    """

    available_tools: tuple[str, ...]
    capability_summary: dict[str, str]
    max_attempts: int = 2


class PlanningStage:
    """规划阶段（LLM 节点 + 确定性校验）。"""

    name = StageName.PLANNING
    executor = Executor.LLM

    def __init__(
        self,
        client: LLMClient,
        registry: ToolRegistry,
        data: PlanningInput,
    ) -> None:
        self.client = client
        self.registry = registry
        self.data = data

    def run(self, ctx: RunContext) -> StageOutcome:
        if ctx.incident is None:
            return StageOutcome(
                stage=self.name,
                status="ABORTED",
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少 Incident，规划阶段无法开始",
            )

        validator = PlanValidator(self.registry, allowed_incident_ref=ctx.incident.incident_id)
        errors: list[str] = []
        calls_before = ctx.budget.llm_calls

        for attempt in range(1, self.data.max_attempts + 1):
            request = LLMRequest(
                task=TASK_PLAN_RECIPE,
                messages=(
                    LLMMessage(role="system", content=PLANNING_PROMPT),
                    LLMMessage(
                        role="user",
                        content=(
                            f"Incident={ctx.incident.incident_id}; "
                            f"指标={ctx.incident.metric_ids}; "
                            f"可用工具={list(self.data.available_tools)}"
                        ),
                    ),
                ),
                schema_name="EvalRecipe",
                context_summary={
                    "incident_ref": ctx.incident.incident_id,
                    "attempt": attempt,
                    "capability": self.data.capability_summary,
                },
            )

            try:
                response = self.client.complete(request, ctx.budget)
            except LLMBudgetExceeded as exc:
                # 阶段状态描述「本阶段发生了什么」，终态由主控统一写入：
                # 能走到这里说明前一次尝试已经生成了计划，只是没有预算继续。
                phase = "PLAN_OK" if attempt > 1 else "BUDGET_EXCEEDED"
                ctx.add_note("planning", str(exc), error_code=exc.error_code)
                return StageOutcome(
                    stage=self.name,
                    status=phase,
                    terminal_state=AgentRunTerminalState.BUDGET_EXCEEDED,
                    message=exc.message,
                    llm_calls=ctx.budget.llm_calls - calls_before,
                )

            try:
                recipe = parse_recipe(response.raw)
            except Exception as exc:  # 仅捕获本项目定义的 LLMOutputInvalid
                if not _is_llm_output_invalid(exc):
                    raise
                errors.append(str(exc))
                continue

            outcome = validator.validate(recipe, ctx.budget)
            if outcome.ok:
                ctx.recipe = recipe
                return StageOutcome(
                    stage=self.name,
                    status="PLAN_OK",
                    message=f"计划 {recipe.recipe_id} 通过校验，共 {len(recipe.steps)} 步",
                    llm_calls=ctx.budget.llm_calls - calls_before,
                    extra={"recipe_ref": recipe.recipe_id, "attempts": attempt},
                )

            errors.extend(outcome.errors)
            # §3.6.2：计划修正重试独立计数，不等于证据驱动再规划
            if not ctx.budget.consume_plan_validation():
                ctx.add_note(
                    "planning",
                    "计划校验重试次数已用尽",
                    error_code="PLAN_VALIDATION_RETRY_EXHAUSTED",
                    errors=outcome.errors,
                )
                return StageOutcome(
                    stage=self.name,
                    status=AgentRunTerminalState.PLAN_FAILED.value,
                    terminal_state=AgentRunTerminalState.PLAN_FAILED,
                    message=f"计划校验失败且重试已用尽: {'; '.join(outcome.errors)}",
                    llm_calls=ctx.budget.llm_calls - calls_before,
                    extra={"errors": outcome.errors},
                )

        ctx.add_note("planning", "计划多次尝试仍未通过校验", errors=errors)
        return StageOutcome(
            stage=self.name,
            status=AgentRunTerminalState.PLAN_FAILED.value,
            terminal_state=AgentRunTerminalState.PLAN_FAILED,
            message=f"计划校验失败: {'; '.join(errors)}",
            llm_calls=ctx.budget.llm_calls - calls_before,
            extra={"errors": errors},
        )


def _is_llm_output_invalid(exc: BaseException) -> bool:
    from openkb_eval.core.errors import LLMOutputInvalid

    return isinstance(exc, (LLMOutputInvalid, PlanValidationError))


__all__ = ["PLANNING_PROMPT", "PlanningInput", "PlanningStage"]
