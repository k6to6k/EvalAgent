"""诊断评测任务的轮询、重试、本地模拟服务与续查。"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from math import isfinite
from threading import Lock
from typing import Any, Protocol, TypeVar
from uuid import uuid4

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import EvidenceSource, MetricResultStatus, RecipeStep
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.batch_trace import diagnostic_id, identifier
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.tools.base import MockToolBase
from openkb_eval.evolve.tools.mock_tools import METRIC_RUN_SPEC


@dataclass(frozen=True)
class MetricTaskPolicy:
    poll_start_s: float = 2.0
    poll_max_s: float = 10.0
    total_timeout_s: float = 900.0
    judge_timeout_s: float = 60.0
    # 创建、轮询和结果查询共用同一个步骤重试额度。
    max_retries: int = 3

    def __post_init__(self) -> None:
        times = (self.poll_start_s, self.poll_max_s, self.total_timeout_s, self.judge_timeout_s)
        if any(
            type(value) not in (int, float) or not isfinite(value) or value <= 0
            for value in times
        ):
            raise ValueError("评测轮询与超时配置必须为有限正数")
        if self.poll_max_s < self.poll_start_s:
            raise ValueError("轮询上限不得小于起始间隔")
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 3:
            raise ValueError("网络请求重试次数必须在 0 至 3 之间")


class MetricTaskState(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    N_A = "N_A"


@dataclass(frozen=True)
class MetricTaskStatus:
    task_id: str
    state: MetricTaskState
    batch_id: str | None = None
    reason: str = ""
    provider_status: str | None = None
    provider_error_code: str | None = None


@dataclass(frozen=True)
class MetricTaskReceipt:
    task_id: str
    status: str
    progress: int | None
    report_ids: tuple[str, ...]
    report_status: str
    request_body: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class MetricTaskContinuation:
    receipt: MetricTaskReceipt
    batch_id: str | None
    request_retry_count: int


class MetricServiceError(Exception):
    """服务拒绝请求时的 HTTP 状态和已校验的错误标识。"""

    def __init__(
        self, http_status: int, *, provider_code: str | None = None,
        provider_request_id: str | None = None,
    ) -> None:
        super().__init__(f"Metric HTTP {http_status}")
        self.http_status = http_status
        self.provider_code = provider_code
        self.provider_request_id = provider_request_id


class MetricTaskService(Protocol):
    def create(
        self, request: Mapping[str, Any], *, headers: Mapping[str, str],
        timeout_s: float, judge_timeout_s: float,
    ) -> str | MetricTaskReceipt: ...

    def poll(self, task_id: str, *, timeout_s: float) -> MetricTaskStatus: ...

    def result(self, task_id: str, batch_id: str, *, timeout_s: float) -> dict[str, Any]: ...


@dataclass
class _MockTask:
    request: dict[str, Any]
    batch_id: str
    pending_polls: int
    completed: bool = False


class MockMetricTaskService:
    """内存任务服务。每个幂等键仅创建一次任务，任务完成后才公开批次 ID。"""

    def __init__(self, fixtures: dict[str, Any], *, pending_polls: int = 1) -> None:
        if type(pending_polls) is not int or pending_polls < 0:
            raise ValueError("Mock 等待轮询次数应为非负整数")
        self._fixtures = deepcopy(fixtures)
        self._pending_polls = pending_polls
        self._tasks: dict[str, _MockTask] = {}
        self._ids_by_key: dict[str, str] = {}
        self._lock = Lock()
        self.calls: list[dict[str, Any]] = []

    def create(
        self, request: Mapping[str, Any], *, headers: Mapping[str, str],
        timeout_s: float, judge_timeout_s: float,
    ) -> str:
        key = headers.get("Idempotency-Key")
        self.calls.append({
            "operation": "create", "diagnostic_id": request.get("diagnostic_id"),
            "idempotency_key": key, "timeout_s": timeout_s, "judge_timeout_s": judge_timeout_s,
        })
        if not key or not request.get("diagnostic_id") or not request.get("metric_id"):
            raise MetricServiceError(400)
        with self._lock:
            task_id = self._ids_by_key.get(key)
            if task_id is not None:
                if self._tasks[task_id].request != request:
                    raise MetricServiceError(409)
                return task_id
            task_id = f"MOCK-TASK-{uuid4().hex}"
            self._tasks[task_id] = _MockTask(
                deepcopy(dict(request)), f"MOCK-BATCH-{uuid4().hex}", self._pending_polls,
            )
            self._ids_by_key[key] = task_id
            return task_id

    def poll(self, task_id: str, *, timeout_s: float) -> MetricTaskStatus:
        self.calls.append({"operation": "poll", "task_id": task_id, "timeout_s": timeout_s})
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise MetricServiceError(404)
            if task.pending_polls:
                task.pending_polls -= 1
                return MetricTaskStatus(task_id, MetricTaskState.RUNNING)
            if task.request["metric_id"] not in self._fixtures:
                return MetricTaskStatus(task_id, MetricTaskState.N_A, reason="Mock：无可用指标结果")
            task.completed = True
            return MetricTaskStatus(task_id, MetricTaskState.COMPLETED, task.batch_id)

    def result(self, task_id: str, batch_id: str, *, timeout_s: float) -> dict[str, Any]:
        self.calls.append({
            "operation": "result", "task_id": task_id, "batch_id": batch_id, "timeout_s": timeout_s,
        })
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or batch_id != task.batch_id:
                raise MetricServiceError(404)
            if not task.completed:
                raise MetricServiceError(409)
            return deepcopy(self._fixtures[task.request["metric_id"]])


_Response = TypeVar("_Response")


def metric_task_identity(
    ctx: RunContext, step: RecipeStep, *, is_mock: bool = True,
) -> tuple[str, str]:
    """同一诊断运行+轮次+步骤的幂等标识，与批次追溯共用 diagnostic_id 口径。"""
    if not ctx.run_id.strip() or type(ctx.round) is not int or ctx.round < 1:
        raise ToolCallFailed(
            "诊断运行 ID 与轮次无效", probe=METRIC_RUN_SPEC.name,
            error_code="METRIC_CONTEXT_REQUIRED", detail={"is_mock": is_mock, "retryable": False},
        )
    identity = json.dumps([ctx.run_id, ctx.round, step.step_id], ensure_ascii=False)
    return diagnostic_id(ctx.run_id, ctx.round), hashlib.sha256(identity.encode("utf-8")).hexdigest()


class MetricTaskRunner:
    """按同一诊断作用域创建任务、轮询并回读指标结果。"""

    spec = METRIC_RUN_SPEC

    def __init__(
        self, service: MetricTaskService, *, is_mock: bool, policy: MetricTaskPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._service = service
        self.is_mock = is_mock
        self.policy = policy if policy is not None else MetricTaskPolicy()
        self._monotonic = monotonic
        self._sleep = sleep

    def invoke_for_step(
        self, ctx: RunContext, step: RecipeStep, params: dict[str, Any], *,
        continuation: MetricTaskContinuation | None = None,
    ) -> ToolOutput:
        diagnostic, request_key = metric_task_identity(ctx, step, is_mock=self.is_mock)
        headers = {"Idempotency-Key": request_key}
        request = {**params, "diagnostic_id": diagnostic}
        metric_id = params.get("metric_id")
        deadline = self._monotonic() + self.policy.total_timeout_s
        task_id: str | None = None
        batch_id = continuation.batch_id if continuation is not None else None
        receipt: MetricTaskReceipt | None = None
        provider_status: str | None = None
        request_retries = continuation.request_retry_count if continuation is not None else 0
        summary_suffix = "（Mock）" if self.is_mock else ""
        no_result_reason = "Mock：无可用指标结果" if self.is_mock else "无可用指标结果"

        def metadata() -> dict[str, Any]:
            data: dict[str, Any] = {
                "diagnostic_id": diagnostic, "task_id": task_id, "batch_id": batch_id,
                "idempotency_key": request_key, "request_retry_count": request_retries,
                "is_mock": self.is_mock,
            }
            if provider_status is not None:
                data["provider_task_status"] = provider_status
            if receipt is not None:
                data["request_receipt"] = {
                    "task_id": receipt.task_id, "status": receipt.status,
                    "progress": receipt.progress, "report_ids": list(receipt.report_ids),
                    "report_status": receipt.report_status,
                }
                if receipt.request_body is not None:
                    data["metric_request"] = dict(receipt.request_body)
            return data

        def failure(
            code: str, reason: str, phase: str, *, status: int | None = None,
            provider_error: MetricServiceError | None = None,
        ) -> ToolCallFailed:
            detail = {**metadata(), "phase": phase, "http_status": status, "retryable": False}
            if provider_error is not None:
                detail["provider_error_code"] = provider_error.provider_code
                detail["provider_request_id"] = provider_error.provider_request_id
            return ToolCallFailed(
                reason, probe=self.spec.name, error_code=code, detail=detail,
            )

        def remaining(phase: str) -> float:
            seconds = deadline - self._monotonic()
            if seconds <= 0:
                raise failure("METRIC_TIMEOUT", "评测任务超过总时限", phase)
            return seconds

        def wait(seconds: float, phase: str) -> None:
            self._sleep(min(seconds, remaining(phase)))

        def call(phase: str, request_once: Callable[[float], _Response]) -> _Response:
            nonlocal request_retries
            delay = self.policy.poll_start_s
            retrying = False
            while True:
                seconds = remaining(phase)
                if retrying:
                    request_retries += 1
                    ctx.budget.consume_tool_retry()
                http_status = None
                provider_error = None
                try:
                    return request_once(seconds)
                except MetricServiceError as exc:
                    provider_error = exc
                    http_status = exc.http_status
                    can_retry = 500 <= http_status <= 599
                    code = "METRIC_HTTP_ERROR"
                except TimeoutError:
                    can_retry = True
                    code = "METRIC_TIMEOUT"
                except ConnectionError:
                    can_retry = True
                    code = "METRIC_TRANSPORT_FAILED"
                except ToolCallFailed as exc:
                    exc.detail = {
                        **metadata(), "phase": phase, **exc.detail,
                        "is_mock": self.is_mock, "retryable": False,
                    }
                    raise
                if not can_retry or request_retries >= self.policy.max_retries:
                    raise failure(
                        code, f"评测任务 {phase} 请求失败", phase,
                        status=http_status, provider_error=provider_error,
                    ) from None
                wait(delay, phase)
                delay = min(delay * 2, self.policy.poll_max_s)
                retrying = True

        accepted: str | MetricTaskReceipt
        if continuation is not None:
            accepted = continuation.receipt
        else:
            accepted = call("create", lambda timeout: self._service.create(
                request, headers=headers, timeout_s=timeout,
                judge_timeout_s=self.policy.judge_timeout_s,
            ))
        start_phase = "poll" if continuation is not None else "create"
        created_task_id = accepted.task_id if isinstance(accepted, MetricTaskReceipt) else accepted
        if (
            not isinstance(created_task_id, str)
            or not created_task_id.strip() or created_task_id == diagnostic
        ):
            raise failure("METRIC_PROTOCOL_INVALID", "评测任务受理回执无有效 task_id", start_phase)
        task_id = created_task_id
        if isinstance(accepted, MetricTaskReceipt):
            receipt = accepted
            provider_status = accepted.status
        # 受理回包抵达本地期限之后也要保留任务标识，供后续按 ID 查询。
        remaining(start_phase)

        def na(reason: str, payload: Mapping[str, Any] | None = None) -> ToolOutput:
            return ToolOutput(
                ok=True, payload={
                    **(payload or {}), "metric_id": metric_id, "status": "N_A",
                    "reason": reason, **metadata(),
                },
                summary=f"metric {metric_id} 返回 N/A{summary_suffix}",
                evidence_source=EvidenceSource.METRIC_RESULT,
                is_mock=self.is_mock,
            )

        interval = self.policy.poll_start_s
        if continuation is None:
            wait(interval, "poll")
            interval = min(interval * 2, self.policy.poll_max_s)
        while True:
            status = call(
                "poll", lambda timeout: self._service.poll(created_task_id, timeout_s=timeout),
            )
            if not isinstance(status, MetricTaskStatus) or status.task_id != task_id:
                raise failure("METRIC_PROTOCOL_INVALID", "轮询返回了另一评测任务", "poll")
            if status.provider_status is not None:
                provider_status = status.provider_status
            if status.state == MetricTaskState.N_A:
                remaining("poll")
                return na(status.reason or no_result_reason)
            if status.state == MetricTaskState.FAILED:
                remaining("poll")
                error = failure("METRIC_TASK_FAILED", status.reason or "评测任务进入失败终态", "poll")
                if status.provider_error_code is not None:
                    error.detail["provider_error_code"] = status.provider_error_code
                raise error
            if status.state == MetricTaskState.COMPLETED:
                completed_batch_id = status.batch_id
                if (
                    not isinstance(completed_batch_id, str) or not completed_batch_id.strip()
                    or completed_batch_id in (task_id, diagnostic)
                ):
                    raise failure("METRIC_PROTOCOL_INVALID", "完成回执无独立 batch_id", "poll")
                if batch_id is not None and completed_batch_id != batch_id:
                    raise failure("METRIC_RESUME_BATCH_MISMATCH", "续查返回了另一评测批次", "poll")
                batch_id = completed_batch_id
                remaining("poll")
                break
            if status.state != MetricTaskState.RUNNING:
                raise failure("METRIC_PROTOCOL_INVALID", "轮询返回未知任务状态", "poll")
            wait(interval, "poll")
            interval = min(interval * 2, self.policy.poll_max_s)

        payload = call("result", lambda timeout: self._service.result(
            created_task_id, completed_batch_id, timeout_s=timeout,
        ))
        remaining("result")
        if not isinstance(payload, dict) or payload.get("metric_id", metric_id) != metric_id:
            raise failure("METRIC_PROTOCOL_INVALID", "结果与请求的指标不一致", "result")
        if any(key in payload and payload[key] != reference for key, reference in (
            ("task_id", task_id), ("batch_id", batch_id), ("diagnostic_id", diagnostic),
        )):
            raise failure("METRIC_PROTOCOL_INVALID", "结果回执与本轮评测标识不一致", "result")
        result_status = payload.get("status")
        if result_status not in tuple(item.value for item in MetricResultStatus):
            raise failure("METRIC_PROTOCOL_INVALID", "结果没有有效的指标终态", "result")
        if result_status == MetricResultStatus.N_A.value:
            return na(str(payload.get("reason") or no_result_reason), payload)
        summary_result = (
            "点估计" if result_status == MetricResultStatus.MEASURABLE.value else result_status
        )
        locator = None if self.is_mock else identifier(payload.get("result_ref"))
        # 指标证据必须带可判定事实：只看「返回点估计」无法区分真实劣化与样本/覆盖不足。
        summary_text = f"metric {metric_id} 返回 {summary_result}{summary_suffix}"
        score = payload.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            summary_text += f"={score:.4f}"
        sample_view = payload.get("sample")
        if isinstance(sample_view, Mapping):
            valid = sample_view.get("valid_count")
            total = sample_view.get("total_count")
            excluded = sample_view.get("excluded_count")
            if valid is not None:
                summary_text += f"；有效样本 {valid}/{total}"
                if excluded:
                    summary_text += f"（排除 {excluded}）"
        coverage = payload.get("coverage")
        if isinstance(coverage, Mapping):
            summary_text += (
                f"；覆盖 counted={coverage.get('counted_count')}/"
                f"{coverage.get('selected_count')}"
                f" complete={coverage.get('complete')}"
            )
        lower, upper = payload.get("ci_lower"), payload.get("ci_upper")
        if isinstance(lower, (int, float)) and isinstance(upper, (int, float)):
            summary_text += f"；置信区间 [{lower:.4f}, {upper:.4f}]"
        reason = payload.get("reason") or payload.get("provider_reason")
        if isinstance(reason, str) and reason.strip() and result_status != MetricResultStatus.MEASURABLE.value:
            summary_text += f"；原因：{reason.strip()[:120]}"
        record_kind = payload.get("record_kind")
        if isinstance(record_kind, str) and record_kind:
            summary_text += f"；记录类别 {record_kind}"
        return ToolOutput(
            ok=True, payload={**payload, **metadata()},
            summary=summary_text,
            evidence_source=EvidenceSource.METRIC_RESULT,
            evidence_locator=locator,
            is_mock=self.is_mock,
        )


class AsyncMetricRunTool(MetricTaskRunner):
    """Action 使用的真实任务交接工具：传输与凭据留在注入的服务里。"""

    def __init__(
        self, service: MetricTaskService, *, policy: MetricTaskPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(service, is_mock=False, policy=policy, monotonic=monotonic, sleep=sleep)

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        raise ToolCallFailed(
            "异步 Metric 工具需要诊断运行与步骤上下文",
            probe=self.spec.name, error_code="METRIC_CONTEXT_REQUIRED",
            detail={"is_mock": self.is_mock, "retryable": False},
        )


class AsyncMockMetricRunTool(MetricTaskRunner, MockToolBase):
    """供 Action 注册的模拟任务工具。"""

    def __init__(
        self, service: MetricTaskService, *, policy: MetricTaskPolicy | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(service, is_mock=True, policy=policy, monotonic=monotonic, sleep=sleep)

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        raise ToolCallFailed(
            "异步 Metric 工具需要诊断运行与步骤上下文",
            probe=self.spec.name, error_code="METRIC_CONTEXT_REQUIRED",
            detail={"is_mock": True, "retryable": False},
        )


__all__ = [
    "AsyncMetricRunTool",
    "AsyncMockMetricRunTool",
    "MetricServiceError",
    "MetricTaskContinuation",
    "MetricTaskPolicy",
    "MetricTaskReceipt",
    "MetricTaskRunner",
    "MetricTaskService",
    "MetricTaskState",
    "MetricTaskStatus",
    "MockMetricTaskService",
    "metric_task_identity",
]
