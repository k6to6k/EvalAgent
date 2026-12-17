"""③ 行动阶段（Action）。

依据 v3.0 §4：
- 执行器按**已通过校验的** ``EvalRecipe.steps`` 顺序执行，不临时增删步骤（§4.1 第 1 条）。
- 结果状态须区分：成功 / 能力不支持 / 协商失败 / 执行失败 / 无法判定 / 预算未执行完（§4.4）。
- 执行前再走一次准入检查（工具可能在规划后被取消注册），未知工具与非法参数在此被拒绝（§7.6）。
- 每步记录状态、耗时、错误与证据引用（§4.9.2 AG-05），证据供归因阶段回指。
- 注入类操作本期不开放；若计划中出现，校验阶段已被拒绝，这里再兜底拒绝（R-8）。

本轮 Mock 边界：工具为 Mock 实现，不访问任何真实系统；指标结果由 fixture 提供。

错误码归一约定：``StepResult.error_code`` 一律为**字符串**（``"1001"`` / ``"INVALID_ARGUMENT"``）。
``ToolCallFailed.error_code`` 是字符串，``ToolOutput.error_code`` 是整数，统一用
``_normalize_error_code()`` 转换，避免同一字段出现两种类型。

工具失败的三条路径与处理（内部契约，2026-10-27 收敛）：
    A. 工具抛 ``ToolCallFailed``            → 按错误码映射步骤状态（默认 ``FAILED``）
    B. 工具返回 ``ToolOutput(ok=False)``     → **防御性判失败**：不生成证据、不记 ``OK``；
       错误码取 ``ToolOutput.error_code``，缺失时记内部码 ``CONTRACT_VIOLATION``
    C. 工具返回 ``ToolOutput(ok=True)``      → 生成证据、记 ``OK``
路径 B 是"实现未按契约抛异常"时的兜底，不得依赖所有实现都守约（2026-10-27 修复）。
"""

from __future__ import annotations

import time

from openkb_eval.core.errors import ToolCallFailed, ToolCallRejected
from openkb_eval.core.models import (
    ActionReport,
    AgentRunTerminalState,
    EvidenceRef,
    EvidenceSource,
    Executor,
    RecipeStep,
    StageName,
    StepResult,
    StepStatus,
)
from openkb_eval.core.registry import ToolRegistry
from openkb_eval.core.tool_result import CONTRACT_VIOLATION, ProbeErrorCode, ToolOutput
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.stages.base import StageOutcome

#: §8.4.1 错误码（字符串形式）→ 步骤状态映射（错误语义决定状态，不由调用方随意指定）。
#: 表中未列出的码（例如尚未纳入正式基线的 2004）一律按 ``FAILED`` 处理——保守、不猜测语义。
_ERROR_CODE_TO_STATUS: dict[str, StepStatus] = {
    str(ProbeErrorCode.TIMEOUT): StepStatus.FAILED,
    str(ProbeErrorCode.INVALID_ARGUMENT): StepStatus.FAILED,
    str(ProbeErrorCode.VERSION_INCOMPATIBLE): StepStatus.FAILED,
    str(ProbeErrorCode.NOT_SUPPORTED): StepStatus.NOT_SUPPORTED,
    str(ProbeErrorCode.RETRIEVAL_FAILED): StepStatus.FAILED,
    str(ProbeErrorCode.QUOTA_EXHAUSTED): StepStatus.SKIPPED_BY_BUDGET,
    str(ProbeErrorCode.INTERNAL_ERROR): StepStatus.UNCERTAIN,
    str(ProbeErrorCode.AUTH_FAILED): StepStatus.FAILED,
    str(ProbeErrorCode.POLICY_REJECTED): StepStatus.FAILED,
}


def _normalize_error_code(code: str | int | None) -> str | None:
    """统一错误码类型：python 侧一律转字符串；``None`` 原样返回。"""
    return None if code is None else str(code)


class ActionStage:
    """行动阶段（确定性执行链）。"""

    name = StageName.ACTING
    executor = Executor.DETERMINISTIC

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    @staticmethod
    def _check_ok_output(
        output: object,
    ) -> tuple[StepStatus, str, str, bool] | None:
        """检查工具返回值是否符合内部契约；不合规时返回失败处理所需的四元组。

        返回 ``None`` 表示"可以按成功处理"；返回四元组表示"必须按失败处理"：
        ``(步骤状态, 错误码, 脱敏后的错误信息, is_mock)``。

        为什么放在执行器而不是工具基类：契约必须由**调用方**兜底，
        不能假设第三方/真实适配器都继承 ``MockToolBase``（它是 Mock 专用基类）。
        """
        if not isinstance(output, ToolOutput):
            return (
                StepStatus.FAILED,
                CONTRACT_VIOLATION,
                f"工具返回类型不符合契约（期望 ToolOutput，实际 {type(output).__name__}）",
                True,
            )
        if output.ok:
            return None
        # ok=False：错误码缺省视为契约违例，但仍保留工具给出的可读原因
        error_code = _normalize_error_code(output.error_code) or CONTRACT_VIOLATION
        message = (output.error_message or "").strip() or "工具返回 ok=False 但未提供错误信息"
        status = _ERROR_CODE_TO_STATUS.get(error_code, StepStatus.FAILED)
        return status, error_code, message, output.is_mock

    def _make_evidence(self, step: RecipeStep, output: ToolOutput) -> EvidenceRef:
        """把一次成功的工具输出转成本轮证据。

        ``evidence_id`` 按 ``step_id`` 编号（``EV-01`` 对应第 1 步），失败步骤不产生证据，
        因此 ID 集合不一定连续——归因阶段只能引用真实存在的 ID。
        ``source`` 优先取工具自报的 ``evidence_source``，缺省按工具名前缀推断。
        """
        source = output.evidence_source
        if source is EvidenceSource.PROBE_RAW and not step.tool.startswith("probe."):
            source = EvidenceSource.METRIC_RESULT
        return EvidenceRef(
            evidence_id=f"EV-{step.step_id:02d}",
            source=source,
            locator=f"mock://{step.tool}/step-{step.step_id}",
            supports=step.expected_evidence,
            produced_by_step=step.step_id,
            summary=output.summary,
            is_mock=output.is_mock,
        )

    def run(self, ctx: RunContext) -> StageOutcome:
        if ctx.recipe is None:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.ABORTED.value,
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少已校验的 EvalRecipe，行动阶段不执行",
            )

        results: list[StepResult] = []
        evidence: list[EvidenceRef] = []
        probe_calls = 0
        fatal_reason: str | None = None

        for step in sorted(ctx.recipe.steps, key=lambda s: s.step_id):
            started = time.perf_counter()

            # 执行前准入：未注册 / 参数非法 / 需授权 → 硬性拒绝并记录，不执行
            try:
                spec = self.registry.check_callable(step.tool, step.params)
                tool = self.registry.get(step.tool)
            except ToolCallRejected as exc:
                results.append(
                    StepResult(
                        step_id=step.step_id,
                        tool=step.tool,
                        status=StepStatus.FAILED,
                        error_code=_normalize_error_code(exc.error_code),
                        error_message=exc.message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        is_mock=True,
                    )
                )
                ctx.add_note(
                    "action",
                    f"step {step.step_id} 被拒绝: {exc.message}",
                    error_code=exc.error_code,
                )
                continue

            if spec.layer.value == "PROBE":
                probe_calls += 1
                ctx.budget.consume_probe_call()

            try:
                output = tool.invoke(step.params)
            except ToolCallFailed as exc:
                error_code = _normalize_error_code(exc.error_code)
                status = _ERROR_CODE_TO_STATUS.get(error_code or "", StepStatus.FAILED)
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                results.append(
                    StepResult(
                        step_id=step.step_id,
                        tool=step.tool,
                        status=status,
                        error_code=error_code,
                        error_message=exc.message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        retry_count=ctx.budget.tool_retries,
                        is_mock=bool(detail.get("is_mock", True)),
                    )
                )
                # §4.4：不支持 / 预算类不算致命；其余不可恢复失败直接终止
                if status in {StepStatus.FAILED, StepStatus.UNCERTAIN}:
                    fatal_reason = f"step {step.step_id} 执行失败: {exc.message}"
                ctx.add_note(
                    "action",
                    f"step {step.step_id} 未成功: {exc.message}",
                    error_code=error_code,
                )
                continue

            # 路径 B（防御性）：工具没有按契约抛异常，而是直接返回 ok=False。
            # 不能信任所有实现都守约——否则失败会被记成 OK 并伪造证据（2026-10-27 已证实的缺陷）。
            violation = self._check_ok_output(output)
            if violation is not None:
                status, error_code, error_message, is_mock = violation
                results.append(
                    StepResult(
                        step_id=step.step_id,
                        tool=step.tool,
                        status=status,
                        error_code=error_code,
                        error_message=error_message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        retry_count=ctx.budget.tool_retries,
                        is_mock=is_mock,
                    )
                )
                if status in {StepStatus.FAILED, StepStatus.UNCERTAIN}:
                    fatal_reason = f"step {step.step_id} 执行失败: {error_message}"
                ctx.add_note(
                    "action",
                    f"step {step.step_id} 未成功: {error_message}",
                    error_code=error_code,
                )
                continue

            # 路径 C（成功）：保留证据引用（每步都产出可回查证据）
            evidence_ref = self._make_evidence(step, output)
            evidence.append(evidence_ref)
            results.append(
                StepResult(
                    step_id=step.step_id,
                    tool=step.tool,
                    status=StepStatus.OK,
                    evidence_refs=[evidence_ref.evidence_id],
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    is_mock=output.is_mock,
                )
            )

        report = ActionReport(
            recipe_id=ctx.recipe.recipe_id,
            steps=results,
            evidence=evidence,
            incomplete_reason=fatal_reason,
        )
        ctx.action_report = report

        if fatal_reason and not evidence:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.EXEC_FAILED.value,
                terminal_state=AgentRunTerminalState.EXEC_FAILED,
                message=fatal_reason,
                probe_calls=probe_calls,
                extra={"action": report.model_dump(mode="json")},
            )

        if fatal_reason:
            # 部分成功：保留已完成证据，交给归因阶段，并明确标注未完成原因
            return StageOutcome(
                stage=self.name,
                status="PARTIAL",
                message=f"部分步骤失败：{fatal_reason}；已完成 {len(evidence)} 项取证",
                probe_calls=probe_calls,
                extra={"action": report.model_dump(mode="json")},
            )

        return StageOutcome(
            stage=self.name,
            status="ACTION_OK",
            message=f"执行 {len(results)} 步，产出 {len(evidence)} 份证据",
            probe_calls=probe_calls,
            extra={"action": report.model_dump(mode="json")},
        )


__all__ = ["ActionStage"]
