"""运行记录构造与落地。

依据：
- v3.0 §8.1.7 ``AgentRunLog``；§7.8.3「每次 AgentRun 都必须生成 AgentRunLog，包括
  ``NO_INCIDENT``、失败、证据不足、预算耗尽以及没有产生提案的情况」。
- v3.0 §7.7：追加式记录，不覆盖历史事实；重复保存同一 run_id 视为错误。
- v3.0 P.4：使用 Mock 的阶段只能标记为阶段自测通过 —— 故在日志中强制记录 ``mock_boundary``。
"""

from __future__ import annotations

from openkb_eval.core.models import (
    AgentRunLog,
    AgentRunTerminalState,
    MockBoundary,
    RunCost,
    StageRecord,
    TriggerInfo,
)
from openkb_eval.core.persistence import RunLogStore
from openkb_eval.evolve.context import RunContext


def build_run_log(
    ctx: RunContext,
    stages: list[StageRecord],
    *,
    terminal_state: AgentRunTerminalState,
    completed_scope: str,
    rules_version: str,
) -> AgentRunLog:
    """把运行上下文收敛为 ``AgentRunLog``。

    ``total_cost.llm_calls`` 记录的是**本次运行内发生的 LLM 客户端调用次数**（框架期全部来自
    Mock 客户端）；真实模型调用次数为 0，由 ``mock_boundary.llm=True`` 表达，二者不可混读。
    """
    return AgentRunLog(
        run_id=ctx.run_id,
        previous_run_id=None,
        trigger=TriggerInfo(
            level=ctx.trigger_level,
            source=ctx.trigger_source,
            timestamp=ctx.trigger_time,
        ),
        stages=stages,
        terminal_state=terminal_state,
        completed_scope=completed_scope,
        total_cost=RunCost(
            llm_calls=ctx.budget.llm_calls,
            probe_calls=ctx.budget.probe_calls,
            tokens_in=ctx.budget.tokens_in,
            tokens_out=ctx.budget.tokens_out,
        ),
        mock_boundary=MockBoundary()
        if ctx.is_mock
        else MockBoundary(
            probe=False, metric=False, llm=False, dataset=False, persistence=False, note=""
        ),
        rules_version=rules_version,
    )


class RunLogWriter:
    """运行记录写出器：把 ``AgentRunLog`` 追加到存储，并回读校验可追溯性。"""

    def __init__(self, store: RunLogStore) -> None:
        self.store = store

    def write(self, log: AgentRunLog) -> AgentRunLog:
        self.store.save(log)
        persisted = self.store.get(log.run_id)
        if persisted is None:
            raise RuntimeError(f"运行记录写入后无法回读: {log.run_id}")
        return persisted


__all__ = ["RunLogWriter", "build_run_log"]
