"""测试适配器：为 Agent 执行链提供**可配置的确定性工具**。

边界（重要）
------------
- 这些适配器只实现 ``core.registry.Tool`` 协议（``spec`` + ``invoke``），
  **不是** Probe / Metric / Dataset 的真实实现，也不访问任何网络或数据库；
- 所有输出 ``is_mock=True``，运行记录会被 ``MockBoundary`` 标注为模拟；
- 用途仅为验证「Agent 执行流程 + 工具失败处理」，不得用于对外宣称评测能力。

依据：工程规划 §8.2 测试替身策略；v3.0 §4.4（失败分开记录、不伪造成功）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import (
    EvidenceSource,
    StepStatus,
    ToolLayer,
    ToolSideEffect,
    ToolSpec,
)
from openkb_eval.agent_core.tool_result import CONTRACT_VIOLATION, ProbeErrorCode, ToolOutput

FaultMode = Literal["ok", "raise", "ok_false", "bad_type"]


def make_spec(name: str, *, layer: ToolLayer = ToolLayer.PROBE) -> ToolSpec:
    """生成只读、无凭证的最小工具契约（测试替身专用）。"""
    return ToolSpec(
        name=name,
        layer=layer,
        params_schema={"type": "object"},
        returns_schema={"type": "object"},
        requires_credentials=False,
        requires_operation_auth=False,
        idempotent=True,
        side_effects=ToolSideEffect.READ_ONLY,
        timeout_ms=1_000,
        error_semantics=["1001", "1002", "1004", "2001"],
    )


@dataclass
class MockAdapter:
    """正常路径的模拟适配器：每次调用返回可配置的成功结果。

    Args:
        name: 工具名（参与注册表键与步骤记录）。
        layer: 工具所属层，默认 ``PROBE``。
        payload: 成功时返回的负载，默认 ``{"echo": True}``。
        summary: 证据摘要（写入普通日志，避免整段响应入日志）。
        evidence_source: 该输出生成的证据类型。
    """

    name: str = "probe.audit"
    layer: ToolLayer = ToolLayer.PROBE
    payload: dict[str, Any] = field(default_factory=lambda: {"echo": True})
    summary: str = "mock adapter ok"
    evidence_source: EvidenceSource = EvidenceSource.PROBE_RAW
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.spec = make_spec(self.name, layer=self.layer)

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        self.calls.append(dict(params))
        return ToolOutput(
            ok=True,
            payload=dict(self.payload),
            summary=self.summary,
            evidence_source=self.evidence_source,
            is_mock=True,
        )


@dataclass
class FaultyAdapter:
    """故障路径的模拟适配器：稳定复现工具失败与契约违规。

    四种模式（对应 v3.0 §4.4 与执行器约定 B）：

    ==========  ==============================================  ==================
    mode        行为                                            预期步骤状态
    ==========  ==============================================  ==================
    ``raise``   抛 ``ToolCallFailed``（推荐写法）                ``FAILED``
    ``ok_false`` 返回 ``ok=False`` + ``error_code``（约定 B）     ``FAILED``
    ``bad_type`` 返回不符合契约的类型（如裸 dict）                ``FAILED``/``CONTRACT_VIOLATION``
    ``ok``      正常成功（用于对照）                             ``OK``
    ==========  ==============================================  ==================

    Args:
        name: 工具名。
        mode: 故障模式。
        error_code: 协议错误码（int）；``raise`` 与 ``ok_false`` 共用。
        message: 错误描述。
        payload: 正常/异常返回时附带的负载。
    """

    name: str = "probe.audit"
    mode: FaultMode = "raise"
    error_code: int = ProbeErrorCode.INTERNAL_ERROR
    message: str = "faulty adapter simulated failure"
    payload: dict[str, Any] = field(default_factory=lambda: {"faulty": True})
    layer: ToolLayer = ToolLayer.PROBE
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.spec = make_spec(self.name, layer=self.layer)

    #: 声明该适配器预期产生的步骤状态，便于用例直接断言
    @property
    def expected_step_status(self) -> StepStatus:
        return StepStatus.OK if self.mode == "ok" else StepStatus.FAILED

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        self.calls.append(dict(params))
        if self.mode == "ok":
            return ToolOutput(ok=True, payload=dict(self.payload), summary="faulty(ok)")
        if self.mode == "raise":
            raise ToolCallFailed(
                self.message,
                probe=self.name,
                error_code=str(self.error_code),
                detail={"mode": self.mode, "is_mock": True},
            )
        if self.mode == "ok_false":
            return ToolOutput(
                ok=False,
                payload=dict(self.payload),
                error_code=self.error_code,
                error_message=self.message,
            )
        if self.mode == "bad_type":
            # 故意返回裸 dict：违反 ``Tool.invoke -> ToolOutput`` 契约
            return {"ok": True, "payload": dict(self.payload)}  # type: ignore[return-value]
        raise AssertionError(f"未知的故障模式: {self.mode}")  # pragma: no cover


#: 便于在用例里按名字构造多个适配器
AdapterFactory = Callable[[str], MockAdapter | FaultyAdapter]


__all__ = [
    "CONTRACT_VIOLATION",
    "AdapterFactory",
    "FaultMode",
    "FaultyAdapter",
    "MockAdapter",
    "make_spec",
]
