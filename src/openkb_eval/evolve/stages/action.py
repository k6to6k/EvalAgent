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
    C. 工具返回 ``ToolOutput(ok=True)``      → 检查业务终态，再判断是否生成证据
路径 B 是"实现未按契约抛异常"时的兜底，不得依赖所有实现都守约（2026-10-27 修复）。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from openkb_eval.agent_core.errors import ToolCallFailed, ToolCallRejected
from openkb_eval.agent_core.models import (
    ActionReport,
    AgentRunTerminalState,
    EvidenceRef,
    EvidenceSource,
    Executor,
    MetricResultStatus,
    RecipeStep,
    StageName,
    StepResult,
    StepStatus,
    ToolLayer,
    ToolSideEffect,
    ToolSpec,
)
from openkb_eval.agent_core.registry import Tool, ToolRegistry
from openkb_eval.agent_core.tool_result import CONTRACT_VIOLATION, ProbeErrorCode, ToolOutput
from openkb_eval.evolve.batch_trace import parse_action_batch
from openkb_eval.evolve.context import RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.tools.base import UnimplementedTool

#: §8.4.1 错误码（字符串形式）→ 步骤状态映射（错误语义决定状态，不由调用方随意指定）。
#: 未映射码沿用 ``FAILED`` 兼容路径。协议已定义 2004 且不可重试；其内部状态映射仍待 D-27。
_ERROR_CODE_TO_STATUS: dict[str, StepStatus] = {
    str(ProbeErrorCode.TIMEOUT): StepStatus.FAILED,
    str(ProbeErrorCode.INVALID_ARGUMENT): StepStatus.FAILED,
    str(ProbeErrorCode.VERSION_INCOMPATIBLE): StepStatus.FAILED,
    str(ProbeErrorCode.NOT_SUPPORTED): StepStatus.NOT_SUPPORTED,
    str(ProbeErrorCode.RETRIEVAL_FAILED): StepStatus.FAILED,
    # 2002 是上游服务配额，不等于 Agent 自身预算跳过；2003 未声明结果未知。
    str(ProbeErrorCode.QUOTA_EXHAUSTED): StepStatus.FAILED,
    str(ProbeErrorCode.INTERNAL_ERROR): StepStatus.FAILED,
    str(ProbeErrorCode.AUTH_FAILED): StepStatus.FAILED,
    str(ProbeErrorCode.POLICY_REJECTED): StepStatus.FAILED,
}
# [ENG] 2002 需服务端等待契约；2004 和未知码不在自动重试范围。
_RETRY_CANDIDATE_CODES = frozenset({
    str(ProbeErrorCode.TIMEOUT),
    str(ProbeErrorCode.RETRIEVAL_FAILED),
    str(ProbeErrorCode.INTERNAL_ERROR),
})

_METRIC_UNUSABLE_RESULTS = {
    MetricResultStatus.N_A.value: StepStatus.NOT_SUPPORTED,
    MetricResultStatus.UNCERTAIN.value: StepStatus.UNCERTAIN,
    MetricResultStatus.FAILED.value: StepStatus.FAILED,
}


def _normalize_error_code(code: str | int | None) -> str | None:
    """统一错误码类型：python 侧一律转字符串；``None`` 原样返回。"""
    return None if code is None else str(code)


def _status_for_error(spec: ToolSpec, code: str | None) -> StepStatus:
    """[ENG] 相同数字码在 Probe 与 Dataset 中含义不同。"""
    if spec.layer is ToolLayer.PROBE:
        return _ERROR_CODE_TO_STATUS.get(code or "", StepStatus.FAILED)
    return StepStatus.FAILED


def _can_retry(spec: ToolSpec, code: str | None, retryable: object) -> bool:
    """[ENG] 仅对声明了该错误语义的只读幂等工具自动重试。"""
    return (
        spec.layer is ToolLayer.PROBE
        and code in _RETRY_CANDIDATE_CODES
        and retryable is True
        and code in spec.error_semantics
        and spec.idempotent
        and spec.side_effects is ToolSideEffect.READ_ONLY
    )


@dataclass(frozen=True)
class ActionExecutionPolicy:
    """[ENG] 尝试次数含首次调用；启用重试须显式配置初始等待和上限。"""

    max_attempts: int = 1
    retry_delay_ms: int = 0
    max_retry_delay_ms: int | None = None

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.retry_delay_ms < 0:
            raise ValueError("max_attempts 至少为 1，retry_delay_ms 不得为负")
        if self.max_retry_delay_ms is not None and self.max_retry_delay_ms < self.retry_delay_ms:
            raise ValueError("max_retry_delay_ms 不得小于 retry_delay_ms")
        if self.max_attempts > 1 and (
            self.retry_delay_ms == 0 or self.max_retry_delay_ms is None
        ):
            raise ValueError("启用重试须配置正数 retry_delay_ms 和 max_retry_delay_ms")

    def delay_for_retry_ms(self, retry_number: int) -> int:
        """[ENG] 第一次重试用初始等待，之后翻倍但不超过配置上限。"""
        if retry_number < 1 or self.max_retry_delay_ms is None:
            raise ValueError("retry_number 须为正数，且已配置重试等待上限")
        return min(self.retry_delay_ms * (2 ** (retry_number - 1)),
                   self.max_retry_delay_ms)


@dataclass(frozen=True)
class ActionSummary:
    """[ENG] 从逐步结果计算的事实；不含关键步骤或运行终止判断。"""

    success_count: int
    statuses: frozenset[StepStatus]
    error_codes: frozenset[str | None]
    incomplete_reasons: tuple[str, ...]

    @property
    def incomplete_reason(self) -> str | None:
        return "; ".join(self.incomplete_reasons) or None


@dataclass(frozen=True)
class ProbeAttempt:
    """单次 Probe 调用的审计元数据。"""

    started_at: datetime
    duration_ms: int
    status: str
    error_code: str | None
    error_message: str | None
    trace_id: str | None
    call_id: str | None
    http_status: int | None


@dataclass(frozen=True)
class _Invocation:
    output: object
    failure: ToolCallFailed | ToolCallRejected | None
    retry_count: int
    probe_calls: int
    attempts: tuple[ProbeAttempt, ...]


@dataclass(frozen=True)
class StepObservation:
    """可选审计交接，证据引用仍由 ActionReport 向下游交付。"""

    result: StepResult
    output: ToolOutput | None = None
    evidence: EvidenceRef | None = None
    attempts: tuple[ProbeAttempt, ...] = ()
    error_detail: dict[str, Any] | None = None


def _summarize_step_results(results: list[StepResult]) -> ActionSummary:
    """只读逐步结果，不推断必需步骤、关键能力或补查可行性。"""
    return ActionSummary(
        success_count=sum(result.status is StepStatus.OK for result in results),
        statuses=frozenset(result.status for result in results),
        error_codes=frozenset(result.error_code for result in results),
        incomplete_reasons=tuple(
            f"step {result.step_id} ({result.tool}): "
            f"{result.error_message or result.status.value}"
            for result in results if result.status is not StepStatus.OK
        ),
    )


class ActionStage:
    """行动阶段（确定性执行链）。"""

    name = StageName.ACTING
    executor = Executor.DETERMINISTIC

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        policy: ActionExecutionPolicy | None = None,
        operation_authorized_tools: Collection[str] | None = None,
        step_observer: Callable[[RunContext, RecipeStep, StepObservation], None] | None = None,
    ) -> None:
        self.registry = registry
        self.policy = policy or ActionExecutionPolicy()
        #: 本次运行显式授权的工具名（配置 ``action.inject_enabled`` 时只放行
        #: ``probe.inject``）。默认空集 = 全部按「未授权」处理，符合 REQ-SEC-03。
        self.operation_authorized_tools = frozenset(operation_authorized_tools or ())
        #: qjh：单步执行观察回调（记录每步 Probe 实际调用）。
        self.step_observer = step_observer

    def _is_operation_authorized(self, tool_name: str) -> bool:
        return tool_name in self.operation_authorized_tools

    def _invoke_with_retries(
        self, tool: Tool, spec: ToolSpec, step: RecipeStep, ctx: RunContext,
        *, call_params: dict[str, Any] | None = None,
    ) -> _Invocation:
        """执行工具并捕获实际 Probe 尝试，不为未实现工具生成往返记录。"""
        probe_calls = 0
        attempts: list[ProbeAttempt] = []
        is_probe = spec.layer is ToolLayer.PROBE
        observe_probe = (
            self.step_observer is not None and is_probe and not isinstance(tool, UnimplementedTool)
        )
        invoke_for_step = getattr(tool, "invoke_for_step", None)
        effective_params = call_params if call_params is not None else step.params
        for attempt in range(self.policy.max_attempts):
            if attempt:
                time.sleep(self.policy.delay_for_retry_ms(attempt) / 1000)
                ctx.budget.consume_tool_retry()
            if is_probe:
                probe_calls += 1
                ctx.budget.consume_probe_call()
            started_at = utcnow() if observe_probe else None
            start = time.perf_counter() if observe_probe else 0
            output: object = None
            failure: ToolCallFailed | ToolCallRejected | None = None
            detail: dict[str, Any] = {}
            code: str | None = None
            message: str | None = None
            retryable = False
            try:
                if spec.layer is ToolLayer.METRIC and callable(invoke_for_step):
                    output = invoke_for_step(ctx, step, effective_params)
                else:
                    output = tool.invoke(effective_params)
            except ToolCallRejected as exc:
                # HTTP 请求也有本地校验。该拒绝不代表发出请求。
                return _Invocation(None, exc, attempt, probe_calls, tuple(attempts))
            except ToolCallFailed as exc:
                failure = exc
                code = _normalize_error_code(exc.error_code)
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                message = exc.message
                retryable = detail.get("retryable") is True
            else:
                if isinstance(output, ToolOutput):
                    if isinstance(output.payload, dict):
                        detail = output.payload
                    if not output.ok:
                        code = _normalize_error_code(output.error_code) or CONTRACT_VIOLATION
                        message = output.error_message
                        retryable = output.retryable
                else:
                    code = CONTRACT_VIOLATION
            will_retry = attempt + 1 < self.policy.max_attempts and _can_retry(
                spec, code, retryable,
            )
            if (
                started_at is not None
                and detail.get("request_started") is not False
                and (failure is None or failure.probe in (None, spec.name))
            ):
                http_status = detail.get("http_status")
                if type(http_status) is not int:
                    http_status = None
                if will_retry:
                    call_status = "retry"
                elif isinstance(output, ToolOutput) and output.ok:
                    call_status = "ok"
                elif code == str(ProbeErrorCode.TIMEOUT) and (
                    http_status is None or http_status < 400
                ):
                    call_status = "timeout"
                else:
                    call_status = "error"
                trace_id = detail.get("trace_id")
                call_id = detail.get("call_id")
                attempts.append(ProbeAttempt(
                    started_at=started_at,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    status=call_status,
                    error_code=code,
                    error_message=message,
                    trace_id=trace_id if isinstance(trace_id, str) else None,
                    call_id=call_id if isinstance(call_id, str) else None,
                    http_status=http_status,
                ))
            if not will_retry:
                return _Invocation(output, failure, attempt, probe_calls, tuple(attempts))
        raise AssertionError("至少执行一次工具调用")  # pragma: no cover

    @staticmethod
    def _check_ok_output(
        output: object, spec: ToolSpec,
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
        if not isinstance(output.payload, dict):
            return StepStatus.FAILED, CONTRACT_VIOLATION, "工具返回正文必须为对象", output.is_mock
        if output.ok:
            metric_status = output.payload.get("status")
            if spec.layer is ToolLayer.METRIC and isinstance(metric_status, str):
                step_status = _METRIC_UNUSABLE_RESULTS.get(metric_status)
                if step_status is not None:
                    reason = output.payload.get("reason")
                    message = reason if isinstance(reason, str) and reason.strip() else (
                        f"指标状态 {metric_status}，无可用结果"
                    )
                    return step_status, metric_status, message, output.is_mock
            # 目录是规划元数据，由 RunContext 交接；不冒充诊断证据。
            if spec.layer is ToolLayer.DATASET and spec.name == "dataset.list":
                return None
            locator = (output.evidence_locator or "").strip()
            if not output.is_mock and (
                not locator or locator.startswith(("mock://", "placeholder://"))
            ):
                return (
                    StepStatus.FAILED,
                    CONTRACT_VIOLATION,
                    "真实工具成功响应缺少有效的受控证据引用",
                    False,
                )
            return None
        # ok=False：错误码缺省视为契约违例，但仍保留工具给出的可读原因
        error_code = _normalize_error_code(output.error_code) or CONTRACT_VIOLATION
        message = (output.error_message or "").strip() or "工具返回 ok=False 但未提供错误信息"
        status = _status_for_error(spec, error_code)
        return status, error_code, message, output.is_mock

    def _make_evidence(
        self, step: RecipeStep, spec: ToolSpec, output: ToolOutput,
    ) -> EvidenceRef:
        """把一次成功的工具输出转成本轮证据。

        ``evidence_id`` 按 ``step_id`` 编号（``EV-01`` 对应第 1 步），失败步骤不产生证据，
        因此 ID 集合不一定连续——归因阶段只能引用真实存在的 ID。
        ``source`` 优先取工具自报的 ``evidence_source``，缺省按工具名前缀推断。
        """
        source = output.evidence_source
        if source is EvidenceSource.PROBE_RAW and spec.layer is ToolLayer.METRIC:
            source = EvidenceSource.METRIC_RESULT
        return EvidenceRef(
            evidence_id=f"EV-{step.step_id:02d}",
            source=source,
            locator=(output.evidence_locator or f"mock://{step.tool}/step-{step.step_id}"),
            # A2-1 语义修正：行动阶段只记录事实（summary/locator），支持/反驳假设由归因阶段判断。
            # 不再把计划预期 expected_evidence 冒充为实际证据的支持结论。
            supports="",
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

        def save(
            step: RecipeStep, result: StepResult, invocation: _Invocation | None = None,
            evidence_ref: EvidenceRef | None = None,
        ) -> None:
            results.append(result)
            output = invocation.output if invocation else None
            failure = invocation.failure if invocation else None
            if step.tool == "metric.run":
                payload = output.payload if isinstance(output, ToolOutput) else (
                    failure.detail if failure is not None else None
                )
                if isinstance(payload, dict) and {"diagnostic_id", "batch_id"} <= payload.keys():
                    link = parse_action_batch(
                        payload, run_id=ctx.run_id, round_number=ctx.round, step_id=step.step_id,
                        original=ctx.original_batch, is_mock=result.is_mock,
                        evidence_id=evidence_ref.evidence_id if evidence_ref else None,
                    )
                    if link is not None:
                        ctx.action_batches.append(link)
                    elif payload.get("batch_id") is not None:
                        ctx.add_note("action", "批次未通过诊断关联校验", error_code="METRIC_BATCH_UNBOUND")
            if self.step_observer is not None:
                self.step_observer(ctx, step, StepObservation(
                    result=result,
                    output=output if isinstance(output, ToolOutput) else None,
                    evidence=evidence_ref,
                    attempts=invocation.attempts if invocation else (),
                    error_detail=(
                        failure.detail
                        if failure is not None and isinstance(failure.detail, dict) else None
                    ),
                ))

        for step in sorted(ctx.recipe.steps, key=lambda s: s.step_id):
            started = time.perf_counter()
            # 注入回滚关联：rollback 若未显式给 cleanup_token，则复用本运行最近一次 inject 的凭证。
            call_params = dict(step.params)
            if step.tool == "probe.rollback" and not str(call_params.get("cleanup_token") or "").strip():
                if ctx.pending_cleanup:
                    call_params["cleanup_token"] = ctx.pending_cleanup[-1]["cleanup_token"]
            # 执行前准入：未注册 / 参数非法 / 需授权 → 硬性拒绝并记录，不执行
            try:
                spec = self.registry.check_callable(
                    step.tool,
                    call_params,
                    operation_authorized=self._is_operation_authorized(step.tool),
                    authorized_tools=self.operation_authorized_tools,
                )
                tool = self.registry.get(step.tool)
            except ToolCallRejected as exc:
                save(
                    step,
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

            retries_before = ctx.budget.tool_retries
            invocation = self._invoke_with_retries(tool, spec, step, ctx, call_params=call_params)
            output, failure, retry_count = (
                invocation.output, invocation.failure, invocation.retry_count,
            )
            if spec.layer is ToolLayer.METRIC:
                retry_count = ctx.budget.tool_retries - retries_before
            probe_calls += invocation.probe_calls
            if failure is not None:
                exc = failure
                error_code = _normalize_error_code(exc.error_code)
                status = _status_for_error(spec, error_code)
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                if spec.layer is ToolLayer.DATASET and error_code == "2001":
                    # 资源已下线时不复用旧目录；下一轮须显式规划 dataset.list。
                    ctx.dataset_catalog_snapshot = None
                save(
                    step,
                    StepResult(
                        step_id=step.step_id,
                        tool=step.tool,
                        status=status,
                        error_code=error_code,
                        error_message=exc.message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        retry_count=retry_count,
                        is_mock=bool(detail.get("is_mock", True)),
                    ),
                    invocation,
                )
                ctx.add_note(
                    "action",
                    f"step {step.step_id} 未成功: {exc.message}",
                    error_code=error_code,
                )
                continue

            # 路径 B（防御性）：工具没有按契约抛异常，而是直接返回 ok=False。
            # 不能信任所有实现都守约——否则失败会被记成 OK 并伪造证据（2026-10-27 已证实的缺陷）。
            violation = self._check_ok_output(output, spec)
            if violation is None and step.tool == "metric.run" and isinstance(output, ToolOutput):
                payload = output.payload
                # Legacy, fixture-only metric tools may omit batch identifiers entirely.
                if (not output.is_mock or any(key in payload for key in ("diagnostic_id", "batch_id", "task_id"))) and (
                    parse_action_batch(
                        payload, run_id=ctx.run_id, round_number=ctx.round, step_id=step.step_id,
                        original=ctx.original_batch, evidence_id=None, is_mock=output.is_mock,
                    ) is None
                ):
                    violation = (StepStatus.FAILED, CONTRACT_VIOLATION,
                                 "指标回执未关联独立的本轮动作批次", output.is_mock)
            catalog_snapshot = None
            if violation is None and spec.layer is ToolLayer.DATASET:
                if spec.name == "dataset.list":
                    try:
                        assert isinstance(output, ToolOutput)
                        catalog_snapshot = DatasetCatalogSnapshot.model_validate(output.payload)
                    except (ValidationError, TypeError, ValueError):
                        violation = (
                            StepStatus.FAILED, CONTRACT_VIOLATION,
                            "Dataset 目录工具未返回有效快照", output.is_mock,
                        )
                elif (
                    isinstance(output, ToolOutput)
                    and output.evidence_source is EvidenceSource.PROBE_RAW
                ):
                    violation = (
                        StepStatus.FAILED, CONTRACT_VIOLATION,
                        "Dataset 工具未声明独立证据来源", output.is_mock,
                    )
            if violation is not None:
                status, error_code, error_message, is_mock = violation
                if spec.layer is ToolLayer.DATASET and error_code == "2001":
                    ctx.dataset_catalog_snapshot = None
                save(
                    step,
                    StepResult(
                        step_id=step.step_id,
                        tool=step.tool,
                        status=status,
                        error_code=error_code,
                        error_message=error_message,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        retry_count=retry_count,
                        is_mock=is_mock,
                    ),
                    invocation,
                )
                ctx.add_note(
                    "action",
                    f"step {step.step_id} 未成功: {error_message}",
                    error_code=error_code,
                )
                continue

            if catalog_snapshot is not None:
                ctx.dataset_catalog_snapshot = catalog_snapshot
                save(
                    step,
                    StepResult(
                        step_id=step.step_id, tool=step.tool, status=StepStatus.OK,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        retry_count=retry_count, is_mock=output.is_mock,
                    ),
                    invocation,
                )
                continue

            # 路径 C（成功）：保留证据引用（每步都产出可回查证据）
            assert isinstance(output, ToolOutput)
            # 注入回滚关联：inject 成功保存 cleanup_token（供后续 rollback 复用）；
            # rollback 成功则从待清理列表移除该凭证（已清理）。
            if step.tool == "probe.inject" and isinstance(output.payload, dict):
                token = str(output.payload.get("cleanup_token") or "")
                if token:
                    ctx.pending_cleanup.append(
                        {"step_id": step.step_id, "cleanup_token": token}
                    )
            elif step.tool == "probe.rollback":
                done_token = str(call_params.get("cleanup_token") or "")
                ctx.pending_cleanup = [
                    item for item in ctx.pending_cleanup
                    if str(item.get("cleanup_token") or "") != done_token
                ]
            evidence_ref = self._make_evidence(step, spec, output)
            evidence.append(evidence_ref)
            save(
                step,
                StepResult(
                    step_id=step.step_id,
                    tool=step.tool,
                    status=StepStatus.OK,
                    evidence_refs=[evidence_ref.evidence_id],
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    retry_count=retry_count,
                    is_mock=output.is_mock,
                ),
                invocation,
                evidence_ref,
            )

        summary = _summarize_step_results(results)
        incomplete_reason = summary.incomplete_reason
        report = ActionReport(
            recipe_id=ctx.recipe.recipe_id,
            steps=results,
            evidence=evidence,
            incomplete_reason=incomplete_reason,
        )
        ctx.action_report = report

        if not summary.incomplete_reasons:
            return StageOutcome(
                stage=self.name,
                status="ACTION_OK",
                message=f"执行 {len(results)} 步，产出 {len(evidence)} 份证据",
                probe_calls=probe_calls,
                extra={"action": report.model_dump(mode="json")},
            )

        if summary.success_count:
            # 任何未完成步骤都必须显式交付；已得到的证据仍可供归因使用。
            return StageOutcome(
                stage=self.name,
                status="PARTIAL",
                message=f"部分完成：{incomplete_reason}；已完成 {len(evidence)} 项取证",
                probe_calls=probe_calls,
                extra={"action": report.model_dump(mode="json")},
            )

        # [ENG] 兼容当前 Runner 的暂定终态映射；关键/必需步骤及补查决策待 A 对接。
        if summary.statuses == {StepStatus.NOT_SUPPORTED}:
            terminal = AgentRunTerminalState.NOT_SUPPORTED
        elif summary.error_codes <= {"NOT_AUTHORIZED"}:
            terminal = AgentRunTerminalState.ABORTED
        elif summary.error_codes <= {"TOOL_NOT_REGISTERED", "INVALID_PARAMS"}:
            terminal = AgentRunTerminalState.PLAN_FAILED
        elif StepStatus.FAILED in summary.statuses:
            terminal = AgentRunTerminalState.EXEC_FAILED
        else:
            # 不确定、协商失败或配额限制不等于一次完整成功的执行。
            terminal = AgentRunTerminalState.INSUFFICIENT_EVIDENCE
        return StageOutcome(
            stage=self.name,
            status=terminal.value,
            terminal_state=terminal,
            message=incomplete_reason or "没有可交付证据",
            probe_calls=probe_calls,
            extra={"action": report.model_dump(mode="json")},
        )


__all__ = ["ActionExecutionPolicy", "ActionStage", "ProbeAttempt", "StepObservation"]
