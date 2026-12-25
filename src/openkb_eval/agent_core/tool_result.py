"""工具执行结果的公共契约（core 层）。

为什么放在 core：注册表（准入）和行动阶段（执行）都要用到工具结果类型。
若把它放在 ``evolve/tools``，``core.registry`` 就得反向依赖 evolve 层，形成循环导入。
这里只放**数据结构 + 协议错误码常量**，不含任何执行逻辑。

依据：
- v3.0 §4.4：执行结果须区分「能力不支持 / 协商失败 / 执行失败 / 无法判定 / 预算未执行完」，
  不得统一记为「失败」，更不得伪造成功。
- v3.0 §8.4.1：探针协议错误码。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from openkb_eval.agent_core.models import EvidenceSource

#: 内部契约违例码：工具返回 ok=False 却未携带协议错误码，或返回类型不合契约。
#: 它不是外部协议码（不占 1xxx/2xxx/3xxx 段），只出现在 ``StepResult.error_code`` 与运行备注中。
#: 定义在 core，执行器与测试适配器共用同一常量，避免各写一份字符串。
CONTRACT_VIOLATION = "CONTRACT_VIOLATION"


class ProbeErrorCode:
    """§8.4.1 探针协议错误码常量（避免魔法数字散落）。

    命名对齐需求文档（REQUIREMENTS §3.1.1 / §5.3）：**协议名称是 ``INVALID_ARGUMENT``**。
    历史代码曾用 ``INVALID_PARAMS``，保留为同值别名以兼容既有调用；新代码请用 ``INVALID_ARGUMENT``。

    适配器协议 v1.3 已定义 ``2004 DATA_UNAVAILABLE`` 及不可重试语义。
    它在 Agent 内部的步骤/指标状态映射仍按设计 v3.2 的 D-27 跟踪；
    本表尚未增加对应常量。现有 Action 保留原码并走未映射码的失败路径，
    该兼容行为不代表 D-27 已定版。
    """

    TIMEOUT = 1001
    INVALID_ARGUMENT = 1002
    #: 兼容别名（同值），新代码请改用 ``INVALID_ARGUMENT``
    INVALID_PARAMS = INVALID_ARGUMENT
    VERSION_INCOMPATIBLE = 1003
    NOT_SUPPORTED = 1004
    RETRIEVAL_FAILED = 2001
    QUOTA_EXHAUSTED = 2002
    INTERNAL_ERROR = 2003
    AUTH_FAILED = 3001
    POLICY_REJECTED = 3002


@dataclass(frozen=True)
class ToolOutput:
    """工具执行的唯一结果类型（``Tool.invoke`` 的返回契约）。

    **内部契约（2026-10-27 收敛）**：
    - 正常调用返回 ``ok=True`` 的结果；失败应**抛 ``ToolCallFailed``**（约定 A）。
    - 若实现未按约定抛异常、而是返回 ``ok=False``，执行器 ``ActionStage`` 会**防御性判失败**：
      不生成证据、不记 ``OK``；错误码取 ``error_code``，缺失时记内部码
      ``CONTRACT_VIOLATION``（约定 B）。
      两种写法运行时都安全，但错误码来源不同（前者 ``ToolCallFailed.error_code``，后者本对象）。
    - 类型不合契约（非 ``ToolOutput``）同样被按失败处理，不会被当作成功。
    """

    ok: bool
    payload: dict[str, Any] = field(default_factory=dict)
    #: 协议错误码（如 1001）；与 ``ToolCallFailed.error_code``（字符串）通过 ``str()`` 对应
    error_code: int | None = None
    error_message: str | None = None
    retryable: bool = False
    #: 由该输出生成的证据类型（Probe 原始 / 变更日志 / 指标结果）
    evidence_source: EvidenceSource = EvidenceSource.PROBE_RAW
    #: 证据摘要，写入普通日志（避免把原始响应整段塞进日志，v3.0 §7.8.3）
    summary: str = ""
    #: 真实工具提供的受控证据位置；Mock 工具可留空，由执行器生成 mock:// 引用。
    evidence_locator: str | None = None
    #: 本次输出是否来自模拟实现，写入证据的 ``is_mock``（v3.0 P.4）
    is_mock: bool = True


__all__ = ["CONTRACT_VIOLATION", "ProbeErrorCode", "ToolOutput"]
