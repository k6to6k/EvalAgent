"""运行上下文与预算账本。

依据：
- v3.0 §1.1.2 / §3.6.2：LLM 预算按**一次实际 LLM API 调用**计数，本循环累计，
  达到上限停止新增 LLM 动作；达到 90% 警示（§7.8.4）。
- v3.0 §8.4.4：计划校验重试、工具重试与全循环 LLM 预算**分别计数**，不得混为一个参数。
- v3.0 §7.8.4：Token 用量可作成本统计字段，但不得代替 LLM API 调用数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from openkb_eval.core.errors import LLMBudgetExceeded
from openkb_eval.core.models import (
    ActionReport,
    AgentRunTerminalState,
    AttributionOutput,
    ChangeProposal,
    EvalRecipe,
    EvidenceRef,
    Incident,
    TriggerLevel,
)


class BudgetLedger:
    """预算账本：三个计数器相互独立（v3.0 §8.4.4）。

    - ``llm_calls``        全循环 LLM API 调用（含重新规划），唯一会触发停止的计数器
    - ``plan_validations`` 计划校验重试（受控纠正）
    - ``tool_retries``     工具重试

    Token 只做统计，不参与限额判定。
    """

    def __init__(self, llm_call_limit: int = 0, plan_validation_limit: int = 2) -> None:
        if llm_call_limit < 0:
            raise ValueError("llm_call_limit 不得为负")
        self.llm_call_limit = llm_call_limit
        self.plan_validation_limit = plan_validation_limit
        self.llm_calls = 0
        self.plan_validations = 0
        self.tool_retries = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.probe_calls = 0

    # -- LLM ---------------------------------------------------------------

    @property
    def warning_threshold(self) -> int:
        """90% 警示线（§7.8.4）。上限为 0 表示不限制，警示线也为 0。"""
        return int(self.llm_call_limit * 0.9)

    @property
    def is_warning(self) -> bool:
        return self.llm_call_limit > 0 and self.llm_calls >= self.warning_threshold > 0

    @property
    def is_exhausted(self) -> bool:
        return self.llm_call_limit > 0 and self.llm_calls >= self.llm_call_limit

    def consume_llm_call(self, *, tokens_in: int = 0, tokens_out: int = 0) -> None:
        """在**真实发起**一次 LLM 调用前调用；达上限则抛 ``LLMBudgetExceeded``。"""
        if self.is_exhausted:
            raise LLMBudgetExceeded(
                f"本循环 LLM 调用已达上限 {self.llm_call_limit}，停止新增 LLM 动作",
                error_code="LLM_BUDGET_EXCEEDED",
                detail={"llm_calls": self.llm_calls, "limit": self.llm_call_limit},
            )
        self.llm_calls += 1
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out

    def consume_plan_validation(self) -> bool:
        """登记一次计划校验重试；返回是否仍在允许范围内。"""
        self.plan_validations += 1
        return self.plan_validations <= self.plan_validation_limit

    def consume_tool_retry(self) -> None:
        self.tool_retries += 1

    def consume_probe_call(self) -> None:
        self.probe_calls += 1


def utcnow() -> datetime:
    """统一时区（v3.0 §8.1 使用 timestamp，工程约定 UTC）。"""
    return datetime.now(timezone.utc)


@dataclass
class RunContext:
    """跨阶段传递的运行上下文。

    v3.0 §1.1.1 要求阶段间交接 ``Incident``、计划、证据、归因与提案；本对象集中承载这些产物，
    并附带预算账本与模拟标记。阶段之间**只通过本对象交换数据**，不共享其它全局状态。

    写入约定：每个阶段只**新增**自己的产物字段，不原地改写上游阶段写下的对象
    （例如进化阶段写 ``queued_proposals``，不改 ``attribution_output``）。
    """

    run_id: str
    target_id: str
    trigger_level: TriggerLevel
    trigger_source: str
    trigger_time: datetime
    budget: BudgetLedger
    is_mock: bool = True
    # 运行标识之外的诊断业务字段
    incident: Incident | None = None
    recipe: EvalRecipe | None = None
    action_report: ActionReport | None = None
    attribution_output: AttributionOutput | None = None
    # 进化阶段的产物：通过校验并进入审批队列的提案（**不改写** attribution_output 里的原始提案）
    queued_proposals: list[ChangeProposal] = field(default_factory=list)
    # 提案生命周期（框架期只记录状态流转，不做审批执行）
    proposal_statuses: dict[str, str] = field(default_factory=dict)
    terminal_state: AgentRunTerminalState | None = None
    completed_scope: str = ""
    # 审计用：阶段补充的结构化备注（错误、拒绝原因等），不参与业务判定
    notes: list[dict[str, Any]] = field(default_factory=list)

    # -- 便捷访问 ---------------------------------------------------------

    def add_note(self, stage: str, message: str, **extra: Any) -> None:
        self.notes.append({"stage": stage, "message": message, "at": utcnow().isoformat(), **extra})

    @property
    def evidence(self) -> list[EvidenceRef]:
        return list(self.action_report.evidence) if self.action_report else []

    def evidence_ids(self) -> set[str]:
        return {e.evidence_id for e in self.evidence}


__all__ = ["BudgetLedger", "RunContext", "utcnow"]
