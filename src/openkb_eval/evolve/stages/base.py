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

from openkb_eval.agent_core.models import AgentRunTerminalState, Executor, StageName
from openkb_eval.evolve.context import RunContext


@dataclass
class StageOutcome:
    """阶段执行结果。

    ``terminal_state`` 非空表示本阶段判定运行应当终止（如 ``NO_INCIDENT``、
    ``INSUFFICIENT_EVIDENCE``）；由主控据此写入 ``AgentRunLog``。

    分两类：
    - **确定终止**（感知 ``NO_INCIDENT``、规划 ``ABORTED`` 等）：阶段直接给出 ``terminal_state``；
    - **建议终止**（归因证据不足）：阶段**只给信号**（``status=INSUFFICIENT_EVIDENCE``），
      是否终止、是否回边由主控裁决（``loop.py`` 的 ``need_replan`` 判定）。
      归因不设置 ``terminal_state``，避免「判断」与「调度」耦合在同一字段。
    """

    stage: StageName
    status: str
    terminal_state: AgentRunTerminalState | None = None
    message: str = ""
    llm_calls: int = 0
    probe_calls: int = 0
    extra: dict[str, Any] = field(default_factory=dict)
    #: 阶段建议主控「本轮未得出结论，可继续下一轮」；仅作信号，不决定运行终态。
    signals_replan: bool = False

    @property
    def should_stop(self) -> bool:
        return self.terminal_state is not None


class Stage(Protocol):
    """五阶段统一协议（结构化子类型：只要有 name / executor / run 即满足，无需继承）。"""

    name: StageName
    executor: Executor

    def run(self, ctx: RunContext) -> StageOutcome: ...


__all__ = ["Stage", "StageOutcome"]
