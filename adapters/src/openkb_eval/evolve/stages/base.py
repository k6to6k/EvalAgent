"""阶段接口。

依据：
- v3.0 第 0 周交付项「阶段接口：感知、规划、行动、归因、进化均有明确的输入输出约定及调用入口」。
- v3.0 §7.2：各阶段只写各自的阶段记录，不得把过程状态当成运行终态。

约定：
- 每个阶段只读 / 写 ``RunContext``，不持有跨阶段全局状态；
- 返回 ``StageOutcome`` 表达「本阶段正常结束」或「本阶段决定终止运行」；
- 阶段内部不得直接修改 ``ctx.terminal_state``（由主控统一裁决），避免多处写终态导致不一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from openkb_eval.core.models import AgentRunTerminalState, Executor, StageName
from openkb_eval.evolve.context import RunContext


@dataclass
class StageOutcome:
    """阶段执行结果。

    ``terminal_state`` 非空表示本阶段判定运行应当终止（如 ``NO_INCIDENT``、
    ``INSUFFICIENT_EVIDENCE``）；由主控据此写入 ``AgentRunLog``。
    """

    stage: StageName
    status: str
    terminal_state: AgentRunTerminalState | None = None
    message: str = ""
    llm_calls: int = 0
    probe_calls: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def should_stop(self) -> bool:
        return self.terminal_state is not None


class Stage(Protocol):
    """五阶段统一协议（结构化子类型：只要有 name / executor / run 即满足，无需继承）。"""

    name: StageName
    executor: Executor

    def run(self, ctx: RunContext) -> StageOutcome: ...


__all__ = ["Stage", "StageOutcome"]
