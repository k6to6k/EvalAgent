"""② 规划阶段（Planning）。

依据设计 v3.1：
- §3.1 / §3.2.1：LLM 生成 ``EvalRecipe``，**再由确定性校验器**判断合法性；输入只包含
  ``Incident``、工具及参数 Schema、能力约束与预算，不含金标与凭证。
- §3.5：校验项；硬性拒绝（越权、改正式指标、注入）不靠重试绕过。
- §3.6.1 第 1 类「计划修正」：把上一版计划 + 结构化错误 + 需要修正的字段**真正回传给模型**。
- §3.6.2 / §8.4.4：计划修正重试与全循环 LLM 预算分别是两个计数器。
- §3.2.2：再规划不得删除必需步骤、不得扩大工具权限。

本阶段边界：
- 只做「计划修正」，**不实现**证据驱动的多轮诊断循环（第 2 类再规划）；
- 不直接发 HTTP、不读 API Key，所有模型调用经过 ``LLMClient`` 协议。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from openkb_eval.agent_core.errors import LLMBudgetExceeded, LLMOutputInvalid, PlanValidationError
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    EvalRecipe,
    Executor,
    PerceptionOutcome,
    StageName,
    ToolSpec,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.mock_client import TASK_PLAN_RECIPE
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.stages.default_plan import build_default_recipe
from openkb_eval.evolve.context_builder import build_planning_context
from openkb_eval.evolve.stages.planning_prompt import (
    FORBIDDEN_TOOL_PREFIXES,
    PLANNING_REVISION_PROMPT,
    PLANNING_SYSTEM_PROMPT,
    build_user_prompt,
    correction_context_from,
)
from openkb_eval.evolve.validator import PlanValidator, parse_recipe

#: 兼容旧引用：历史版本把系统提示词定义在本模块。
PLANNING_PROMPT = PLANNING_SYSTEM_PROMPT
PlanObserver = Callable[[RunContext, EvalRecipe, tuple[str, ...]], None]


@dataclass(frozen=True)
class PlanningInput:
    """规划者可见的上下文（v3.1 §3.2.1）。

    刻意不包含：金标原文、被测系统数据库连接、API 密钥、其他 target 的水位。

    ``max_attempts`` 表示 **计划校验失败后的修正次数**（尝试总次数 = 1 + max_attempts），
    与后续 P/A/A 多轮诊断循环的轮数无关。
    """

    available_tools: tuple[str, ...]  # 历史字段：保留兼容；实际可用工具取自 registry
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
        *,
        forbidden_tool_prefixes: Sequence[str] | None = None,
        max_probe_steps: int | None = None,
        recipe_observer: PlanObserver | None = None,
    ) -> None:
        self.client = client
        self.registry = registry
        self.data = data
        # 来自配置 ``planning.*``；``None`` 时沿用模块内既有常量，保持向后兼容。
        self.forbidden_tool_prefixes = (
            tuple(forbidden_tool_prefixes)
            if forbidden_tool_prefixes is not None
            else FORBIDDEN_TOOL_PREFIXES
        )
        self.max_probe_steps = max_probe_steps
        # qjh：每个已解析计划完成校验后的观察回调（B 侧用于记录每版计划校验结果）。
        self.recipe_observer = recipe_observer

    def run(self, ctx: RunContext) -> StageOutcome:
        gap = self._check_entry(ctx)
        if gap is not None:
            return gap

        # D-1（设计方案 v3.3 §7.14）：目录快照由运行控制器启动时加载并注入 RunContext，
        # 规划阶段只读。快照缺失而计划又引用了数据集时，校验第 ④ 项会拒绝该计划——
        # 这是预期行为（不得由规划自行发起 dataset.list）。
        validator = PlanValidator(
            self.registry,
            allowed_incident_ref=ctx.incident.incident_id,
            catalog_snapshot=ctx.dataset_catalog_snapshot,
            forbidden_tool_prefixes=self.forbidden_tool_prefixes,
            max_probe_steps=self.max_probe_steps,
            # A2-2：check_ref 必须引用当前运行有效的补查任务编号。
            valid_check_ids=[
                t.get("check_id") for t in build_planning_context(ctx)["check_tasks"]
                if t.get("check_id")
            ],
            # A2-3：无意义重复动作校验（历史成功执行的相同动作拦截）。
            historical_actions=ctx.build_history_actions(),
        )
        tool_specs = self.registry.list_specs()
        errors: list[str] = []
        corrections: list[str] = []
        correction_context: dict | None = None
        calls_before = ctx.budget.llm_calls

        # 尝试总次数 = 首次 + max_attempts 次修正
        max_tries = max(1, 1 + max(0, self.data.max_attempts))
        # 预算耗尽时保留最后一次解析出的候选计划标识，便于排查是哪一版计划被杀。
        last_parsed_recipe: EvalRecipe | None = None
        for attempt in range(1, max_tries + 1):
            request = self._build_request(ctx, tool_specs, correction_context, attempt)

            try:
                response = self.client.complete(request, ctx.budget)
            except LLMBudgetExceeded as exc:
                ctx.add_note("planning", str(exc), error_code=exc.error_code)
                # A1/11-P01：模型调用预算耗尽时，默认计划不调 LLM，仍可尝试确定性只读取证。
                fallback = self._try_default_plan(ctx, validator, calls_before, errors,
                                                  "LLM 预算耗尽", attempt)
                if fallback is not None:
                    return fallback
                return StageOutcome(
                    stage=self.name,
                    status="BUDGET_EXCEEDED",
                    terminal_state=AgentRunTerminalState.BUDGET_EXCEEDED,
                    message=exc.message,
                    llm_calls=ctx.budget.llm_calls - calls_before,
                    extra={
                        "attempts": attempt,
                        "recipe_ref": getattr(last_parsed_recipe, "recipe_id", ""),
                        "errors": errors,
                    },
                )

            try:
                parsed = parse_recipe(response.raw)
            except (LLMOutputInvalid, PlanValidationError) as exc:
                # 结构非法同样属于「可修正」错误：把错误回传，让模型按 Schema 重新输出
                errors.append(str(exc))
                corrections.append("输出必须是一个符合 EvalRecipe Schema 的 JSON 对象")
                correction_context = correction_context_from(None, errors, corrections)
            else:
                last_parsed_recipe = parsed
                outcome = validator.validate(parsed, ctx.budget, response_received=True)
                # qjh：每个已解析计划完成校验后回调，供 B 侧记录每版计划的校验结果
                if self.recipe_observer is not None:
                    self.recipe_observer(ctx, parsed.model_copy(deep=True), tuple(outcome.errors))
                if outcome.ok:
                    ctx.recipe = parsed
                    return StageOutcome(
                        stage=self.name,
                        status="PLAN_OK",
                        message=f"计划 {parsed.recipe_id} 通过校验，共 {len(parsed.steps)} 步",
                        llm_calls=ctx.budget.llm_calls - calls_before,
                        extra={
                            "recipe_ref": parsed.recipe_id,
                            "attempts": attempt,
                            "corrections_applied": attempt - 1,
                            "correction_feedback": corrections,
                        },
                    )
                errors.extend(outcome.errors)
                corrections.extend(outcome.corrections)
                correction_context = correction_context_from(
                    parsed, outcome.errors, outcome.corrections
                )

            if attempt >= max_tries:
                # 已是最后一次尝试：不再登记修正重试，直接以 PLAN_FAILED 收敛
                break

            # §3.6.2：计划修正重试独立计数，不等于证据驱动再规划
            if not ctx.budget.consume_plan_validation():
                # A1/11-P01：修订预算提前耗尽 → 先尝试确定性默认取证。
                fallback = self._try_default_plan(ctx, validator, calls_before, errors,
                                                  "计划修订预算耗尽", attempt)
                if fallback is not None:
                    return fallback
                ctx.add_note(
                    "planning",
                    "计划校验重试次数已用尽",
                    error_code="PLAN_VALIDATION_RETRY_EXHAUSTED",
                    errors=errors,
                )
                return StageOutcome(
                    stage=self.name,
                    status=AgentRunTerminalState.PLAN_FAILED.value,
                    terminal_state=AgentRunTerminalState.PLAN_FAILED,
                    message=f"计划校验失败且重试已用尽: {'; '.join(errors)}",
                    llm_calls=ctx.budget.llm_calls - calls_before,
                    extra={"errors": errors, "attempts": attempt},
                )

        ctx.add_note("planning", "计划多次尝试仍未通过校验", errors=errors)
        # A1/11-P01：连续校验失败 → 尝试确定性默认取证（不调 LLM）。
        fallback = self._try_default_plan(ctx, validator, calls_before, errors,
                                          "LLM 规划连续校验失败", max_tries)
        if fallback is not None:
            return fallback
        return StageOutcome(
            stage=self.name,
            status=AgentRunTerminalState.PLAN_FAILED.value,
            terminal_state=AgentRunTerminalState.PLAN_FAILED,
            message=f"计划校验失败: {'; '.join(errors)}",
            llm_calls=ctx.budget.llm_calls - calls_before,
            extra={"errors": errors, "attempts": max_tries},
        )

    # -- 内部 -------------------------------------------------------------

    def _try_default_plan(
        self,
        ctx: RunContext,
        validator: PlanValidator,
        calls_before: int,
        errors: list[str],
        reason: str,
        attempts: int = 0,
    ) -> StageOutcome | None:
        """A1/11-P01：确定性默认取证计划；通过原校验器才返回，否则 None。

        不调用 LLM；校验用 ``response_received=True`` 跳过「LLM 预算已耗尽」预检查
        （默认计划只调只读 probe，不消耗 LLM 预算）。其余校验项（工具/参数/证据契约/
        注入/能力）照常执行，不设任何豁免。
        """
        incident = ctx.incident
        assert incident is not None
        built = build_default_recipe(
            incident, registry=self.registry,
            recipe_id=f"DEFAULT-{incident.incident_id}",
            catalog_snapshot=ctx.dataset_catalog_snapshot,
        )
        if built.recipe is None:
            # A1-F2：不可用分支同样用稳定事件编码留痕。
            for code, msg in built.events:
                ctx.add_note("planning", msg, error_code=code)
            ctx.add_note(
                "planning", f"默认取证计划不可用：{built.reason}",
                error_code="DEFAULT_PLAN_UNAVAILABLE", errors=errors,
            )
            return None
        validated = validator.validate(built.recipe, ctx.budget, response_received=True)
        if not validated.ok:
            for code, msg in built.events:
                ctx.add_note("planning", msg, error_code=code)
            ctx.add_note(
                "planning", f"默认取证计划未通过校验：{'; '.join(validated.errors)}",
                error_code="DEFAULT_PLAN_INVALID", errors=errors,
            )
            return None
        if self.recipe_observer is not None:
            self.recipe_observer(ctx, built.recipe.model_copy(deep=True), ())
        ctx.recipe = built.recipe
        # A1-F2：成功分支用稳定事件编码持久化动作选择依据/不可用原因/版本冲突原因。
        for code, msg in built.events:
            ctx.add_note("planning", msg, error_code=code)
        ctx.add_note(
            "planning", f"已采用确定性默认取证计划（{reason}）",
            error_code="DEFAULT_PLAN_USED", default_plan=True,
        )
        return StageOutcome(
            stage=self.name,
            status="PLAN_OK",
            message=f"默认取证计划 {built.recipe.recipe_id} 通过校验（{reason}）",
            llm_calls=ctx.budget.llm_calls - calls_before,
            extra={
                "recipe_ref": built.recipe.recipe_id,
                "default_plan": True,
                "fallback_reason": reason,
                "original_errors": errors,
                "attempts": attempts,
                "default_plan_notes": list(built.notes),
            },
        )

    def _check_entry(self, ctx: RunContext) -> StageOutcome | None:
        """按感知七值决定能否开始规划；返回 ``None`` 表示入口通过。

        只有七值 ``INCIDENT`` 才产出计划；其余五类无事故 / 异常结果不消耗 LLM 调用，
        直接以感知给出的原因收敛。阶段状态记 ``SKIPPED_BY_PERCEPTION``，与「规划自己失败」
        的 ``PLAN_FAILED`` 分开——责任归属不同，排查方向也不同。
        """
        result = ctx.perception
        if result is None:
            # 未经过感知阶段直接进规划（独立调用 / 历史用法）：沿用按 Incident 判定的口径
            if ctx.incident is not None:
                return None
            outcome, reason = "UNKNOWN", "缺少 Incident，规划阶段无法开始"
        elif result.outcome is PerceptionOutcome.INCIDENT and ctx.incident is not None:
            return None
        else:
            outcome, reason = result.outcome.value, result.reason

        if (
            outcome == PerceptionOutcome.NO_INCIDENT.value
            and ctx.terminal_state is not AgentRunTerminalState.ABORTED
        ):
            # 主控已按「无事故」正常收敛，跳过而非失败；调用方显式要求失败时仍按失败记录
            return StageOutcome(
                stage=self.name,
                status="SKIPPED_BY_PERCEPTION",
                message=f"感知未触发建单（{outcome}），不生成计划：{reason}",
            )
        return StageOutcome(
            stage=self.name,
            status="ABORTED",
            terminal_state=AgentRunTerminalState.ABORTED,
            message=f"感知结果 {outcome} 不满足规划前置条件：{reason}",
        )

    def _build_request(
        self,
        ctx: RunContext,
        tool_specs: list[ToolSpec],
        correction_context: dict | None,
        attempt: int,
    ) -> LLMRequest:
        """组装一次规划请求。``task`` 保持不变，Mock 客户端按 task 返回预置输出。"""
        incident = ctx.incident
        assert incident is not None  # run() 入口已检查
        system_prompt = (
            PLANNING_SYSTEM_PROMPT
            if correction_context is None
            else f"{PLANNING_SYSTEM_PROMPT}\n\n{PLANNING_REVISION_PROMPT}"
        )
        plan_ctx = build_planning_context(ctx)
        user_prompt = build_user_prompt(
            incident=incident,
            tool_specs=tool_specs,
            capability_summary=self.data.capability_summary,
            budget=ctx.budget,
            correction_context=correction_context,
            forbidden_prefixes=self.forbidden_tool_prefixes,
            history=plan_ctx["history"],
            round_no=plan_ctx["round"],
            max_rounds=plan_ctx["max_rounds"],
            trigger_level=plan_ctx["trigger_level"],
            unavailable=plan_ctx["unavailable"],
            check_tasks=plan_ctx["check_tasks"],
            history_actions=plan_ctx["history_actions"],
            dataset_options=[
                {
                    "dataset_id": d.dataset_id, "dataset_version": d.dataset_version,
                    "track": d.track, "max_sample_size": d.sampling_constraints.max_sample_size,
                    "strategies": list(d.sampling_constraints.strategies),
                }
                for d in (ctx.dataset_catalog_snapshot.items if ctx.dataset_catalog_snapshot else ())
            ],
        )
        return LLMRequest(
            task=TASK_PLAN_RECIPE,
            messages=(
                LLMMessage(role="system", content=system_prompt),
                LLMMessage(role="user", content=user_prompt),
            ),
            schema_name="EvalRecipe",
            # 摘要只放标识与计数，便于定位问题；不塞入计划正文，也不含任何凭证
            context_summary={
                "incident_ref": incident.incident_id,
                "attempt": attempt,
                "is_correction": correction_context is not None,
                "error_count": len(correction_context["errors"]) if correction_context else 0,
                "round": ctx.round,
                "history_rounds": len(ctx.history),
            },
        )


__all__ = ["PLANNING_PROMPT", "PlanningInput", "PlanningStage"]
