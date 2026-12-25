"""只读 Probe 的单次调用边界；实际中止请求由传输提供器负责。"""

from __future__ import annotations

from typing import Any, Protocol

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed
from openkb_eval.agent_core.models import ToolLayer, ToolSideEffect, ToolSpec
from openkb_eval.agent_core.tool_result import ProbeErrorCode, ToolOutput


class SingleAttemptProbeProvider(Protocol):
    """[ENG] 每次调用只发出一次请求，并在传输层执行 timeout_ms。"""

    def __call__(self, params: dict[str, Any], *, timeout_ms: int) -> ToolOutput:
        ...


class TimedReadOnlyProbeTool:
    """复用 Tool.invoke(params)，把已声明的单次时限交给传输提供器。"""

    def __init__(
        self, spec: ToolSpec, invoke_once: SingleAttemptProbeProvider,
        *, is_mock: bool = False,
    ) -> None:
        if (
            spec.layer is not ToolLayer.PROBE
            or spec.side_effects not in (ToolSideEffect.READ_ONLY, ToolSideEffect.INJECT)
            or spec.timeout_ms <= 0
            or str(ProbeErrorCode.TIMEOUT) not in spec.error_semantics
            or not callable(invoke_once)
        ):
            raise ConfigError(
                "Probe 工具缺少正数超时或 1001 错误语义",
                error_code="PROBE_TIMEOUT_CONTRACT_INCOMPLETE",
                detail={"tool": spec.name},
            )
        self.spec = spec
        self._invoke_once = invoke_once
        self._is_mock = is_mock

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        """[ENG] 仅转换传输提供器明确抛出的超时；不在本层启动后台线程。"""
        try:
            return self._invoke_once(params, timeout_ms=self.spec.timeout_ms)
        except ToolCallFailed:
            raise
        except TimeoutError as exc:
            raise ToolCallFailed(
                "Probe 单次调用超时",
                error_code=str(ProbeErrorCode.TIMEOUT),
                detail={
                    "tool": self.spec.name,
                    "timeout_ms": self.spec.timeout_ms,
                    "retryable": True,
                    "is_mock": self._is_mock,
                },
            ) from exc
        except Exception as exc:
            raise ToolCallFailed(
                "Probe 单次调用失败",
                error_code="PROBE_CALL_FAILED",
                detail={
                    "tool": self.spec.name,
                    "source_error_type": type(exc).__name__,
                    "retryable": False,
                    "is_mock": self._is_mock,
                },
            ) from exc


__all__ = ["SingleAttemptProbeProvider", "TimedReadOnlyProbeTool"]
