"""统一异常层级。

依据：
- CODE_STYLE EC-03：统一异常层级（按 core/probes/adapters/evolve/report 分模块派生），
  禁止裸 ``except`` 与吞异常，对外异常必须携带探针名 / 请求标识 / 时间戳 / 错误码。
- EvalAgent 设计方案 v3.0 §8.4.3：Agent 内部错误类别。
- EvalAgent 设计方案 v3.0 §8.4.1：Probe 协议错误码（1001/1002/1003/1004/2001/2002/2003/3001/3002）。

设计说明：
    §8.4.3 的七个类别是 **Agent 内部处理类别**，不是对外错误码。这里把它们建模为
    ``AgentErrorKind`` 枚举，并由 ``AgentError`` 携带，避免后续实现在日志里各写各的字符串。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any


class AgentErrorKind(str, Enum):
    """v3.0 §8.4.3：Agent 内部错误分类。"""

    CAPABILITY_NEGOTIATION_FAILED = "CAPABILITY_NEGOTIATION_FAILED"
    PLAN_VALIDATION_FAILED = "PLAN_VALIDATION_FAILED"
    LLM_CALL_FAILED = "LLM_CALL_FAILED"
    LLM_OUTPUT_INVALID = "LLM_OUTPUT_INVALID"
    EVIDENCE_INSUFFICIENT = "EVIDENCE_INSUFFICIENT"
    LLM_BUDGET_EXCEEDED = "LLM_BUDGET_EXCEEDED"
    CLEANUP_FAILED = "CLEANUP_FAILED"
    # [ENG] 框架期新增：工具准入拒绝（未知工具 / 非法参数 / 未授权）。
    # v3.0 §8.4.3 的七类是「Agent 内部处理类别」，此处按 §3.5.2「硬性拒绝」单列，
    # 避免与计划校验失败混用同一类别。
    TOOL_CALL_REJECTED = "TOOL_CALL_REJECTED"


class OpenKBError(Exception):
    """所有对外异常的基类。

    EC-03 要求对外异常携带探针名、请求标识、时间戳与错误码；框架期用 ``request_id``
    承载「请求标识」（即 run_id），尚未接入真实探针时 ``probe`` 保持为 ``None``。
    """

    def __init__(
        self,
        message: str,
        *,
        request_id: str | None = None,
        probe: str | None = None,
        error_code: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.request_id = request_id
        self.probe = probe
        self.error_code = error_code
        self.detail: dict[str, Any] = dict(detail or {})
        self.occurred_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> dict[str, Any]:
        """序列化为日志 / 运行记录可用的字典（不含堆栈）。"""
        return {
            "message": self.message,
            "request_id": self.request_id,
            "probe": self.probe,
            "error_code": self.error_code,
            "detail": self.detail,
            "occurred_at": self.occurred_at,
        }

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"{type(self).__name__}({self.message!r})"


class CoreError(OpenKBError):
    """core 层错误（配置、数据模型、注册表）。"""


class ConfigError(CoreError):
    """配置缺失 / 非法（对应 v3.0 §2.4.1 第 3 条：配置异常必须显式报错）。"""


class RegistryError(CoreError):
    """工具注册表错误（重复注册）。"""


class ToolCallRejected(CoreError):
    """执行前即被拒绝的调用：未知工具、非法参数、越权或副作用未授权。

    对应 v3.0 §3.5.2「硬性拒绝」与 §4.4「执行结果状态」。归属 core 层：
    拒绝判定发生在 ``ToolRegistry.check_callable``（core），与 LLM 无关，
    因此单列错误类别 ``TOOL_CALL_REJECTED``，不再借用 ``PLAN_VALIDATION_FAILED``。
    """

    kind = AgentErrorKind.TOOL_CALL_REJECTED


class EvolveError(OpenKBError):
    """evolve 层错误（EvalAgent 自身流程）。子类必须声明自己的 ``kind``。"""

    kind: AgentErrorKind = AgentErrorKind.PLAN_VALIDATION_FAILED


class PlanValidationError(EvolveError):
    """计划未通过确定性校验（v3.0 §3.5）。"""

    kind = AgentErrorKind.PLAN_VALIDATION_FAILED


class ToolCallFailed(EvolveError):
    """工具已执行但返回失败（含超时、不支持、内部错误）。不得伪造成功结果。"""

    kind = AgentErrorKind.EVIDENCE_INSUFFICIENT


class LLMBudgetExceeded(EvolveError):
    """本循环 LLM 调用达到上限（v3.0 §7.8.4）。"""

    kind = AgentErrorKind.LLM_BUDGET_EXCEEDED


class LLMOutputInvalid(EvolveError):
    """LLM 输出结构不合法或引用了无效证据（v3.0 §8.4.3）。"""

    kind = AgentErrorKind.LLM_OUTPUT_INVALID


class EvidenceReferenceError(EvolveError):
    """归因 / 提案引用了本轮不存在的证据（v3.0 §5.5.1、AG-27）。"""

    kind = AgentErrorKind.LLM_OUTPUT_INVALID


__all__ = [
    "AgentErrorKind",
    "ConfigError",
    "CoreError",
    "EvidenceReferenceError",
    "EvolveError",
    "LLMBudgetExceeded",
    "LLMOutputInvalid",
    "OpenKBError",
    "PlanValidationError",
    "RegistryError",
    "ToolCallFailed",
    "ToolCallRejected",
]
