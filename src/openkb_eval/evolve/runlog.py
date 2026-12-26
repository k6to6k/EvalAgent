"""运行记录构造与落地。

依据：
- v3.0 §8.1.7 ``AgentRunLog``；§7.8.3「每次 AgentRun 都必须生成 AgentRunLog，包括
  ``NO_INCIDENT``、失败、证据不足、预算耗尽以及没有产生提案的情况」。
- v3.0 §7.7：追加式记录，不覆盖历史事实；重复保存同一 run_id 视为错误。
- v3.0 P.4：使用 Mock 的阶段只能标记为阶段自测通过 —— 故在日志中强制记录 ``mock_boundary``。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from openkb_eval.agent_core.errors import OpenKBError
from openkb_eval.agent_core.models import (
    AgentRunLog,
    AgentRunTerminalState,
    MockBoundary,
    PerceptionResult,
    RunCost,
    RunLogNote,
    StageName,
    StageRecord,
    TriggerInfo,
)
from openkb_eval.agent_core.persistence import RunLogStore
from openkb_eval.evolve.context import RunContext

if TYPE_CHECKING:
    from openkb_eval.evolve.stages.base import StageOutcome


class PerceptionCaptureError(OpenKBError):
    """实际 handoff 无法构成有效的感知快照；不把它伪装成业务结果。"""

    def __init__(self) -> None:
        super().__init__("感知交接结果不能写入运行记录", error_code="RUNLOG_PERCEPTION_INVALID")


def capture_perception(ctx: RunContext, outcome: StageOutcome) -> None:
    """冻结实际感知结果，其他阶段不能覆盖该快照。"""
    if outcome.stage is not StageName.PERCEIVING:
        return
    ctx.perception = None
    payload = outcome.extra.get("perception")
    if payload is None:
        return
    try:
        snapshot = PerceptionResult.model_validate(payload).model_copy(deep=True)
    except (ValidationError, TypeError, ValueError):
        raise PerceptionCaptureError() from None
    actual_incident = ctx.incident.model_dump(mode="json") if ctx.incident else None
    snapshot_incident = snapshot.incident.model_dump(mode="json") if snapshot.incident else None
    if snapshot.outcome.value != outcome.status or snapshot_incident != actual_incident:
        raise PerceptionCaptureError()
    ctx.perception = snapshot


#: D-3 方案 B：备注文字白名单。只有**固定短语**能进入审计记录。
#:
#: 用白名单而不是黑名单的原因：错误正文、探针 detail、参数原文里可能混入任意内容，
#: 黑名单永远列不全；白名单能保证写进日志的每一句都是代码里预置的固定文本。
_SAFE_NOTE_MESSAGES: frozenset[str] = frozenset({
    "阶段执行被拒绝",
    "阶段发生未预期异常",
    "运行因异常中止",
    "归因未形成结论，无提案可进化，本次运行以证据不足收敛",
    "未执行进化阶段",
    "阶段执行完成",
    # 预算告警固定短语（实际落库以 error_code 为主，文案仅作可读补充）
    "本循环 LLM 调用已达警示线",
    "token 成本已达软预算",
    # T0 零评测侧 LLM：预算闸门拒绝调用的固定说明
    "本次触发级别为 T0（零评测侧 LLM），不允许发起 LLM 调用",
    # §1.3.1 T0 不启动完整诊断闭环
    "T0 触发级别不启动完整诊断闭环",
    # A1/11-P01：确定性默认取证（三种触发原因固定短语，与 planning._try_default_plan 对齐）
    "已采用确定性默认取证计划（LLM 预算耗尽）",
    "已采用确定性默认取证计划（计划修订预算耗尽）",
    "已采用确定性默认取证计划（LLM 规划连续校验失败）",
    # A1-F2：默认取证稳定事件说明（固定短语，与 default_plan.EVENT_* 对齐）
    "默认取证工具不可用（未注册/未实现占位/非只读）",
    "缺少合法 query/question 输入，query/retrieve 默认动作不可用",
    "数据集版本与 Incident 不一致，未绑定该数据集",
    "Incident 中同一数据集存在多个不一致版本，未绑定",
    "数据集不在目录快照中，未绑定",
    "数据集缺少 Incident 版本确认，未绑定",
    "默认取证计划不可用",
    "默认取证计划未通过校验",
})


def _safe_note_message(raw: Any) -> tuple[str | None, bool]:
    """把备注文字压成白名单短语；不在白名单时返回 ``(None, True)``。

    返回值第二项表示「原文被丢弃」，用于在日志里留下 ``message_omitted``，
    避免读日志的人以为这一条本来就没有说明。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    text = raw.strip()
    if text in _SAFE_NOTE_MESSAGES:
        return text, False
    return None, True


def _log_notes(ctx: RunContext) -> list[RunLogNote]:
    aliases = {
        "perception": StageName.PERCEIVING, "planning": StageName.PLANNING,
        "action": StageName.ACTING, "attribution": StageName.ATTRIBUTING,
        "evolution": StageName.EVOLVING,
    }
    result = []
    for note in ctx.notes:
        if not isinstance(note, dict) or not isinstance(note.get("stage"), str):
            continue
        stage = aliases.get(note["stage"])
        if stage is None:
            try:
                stage = StageName(note.get("stage"))
            except (ValueError, TypeError):
                continue
        code = note.get("error_code")
        safe_code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,96}", code) else None
        error_type = note.get("error_type")
        safe_type = error_type if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,95}", error_type) else None
        message, message_omitted = _safe_note_message(note.get("message"))
        stopped = note.get("stopped") is True
        # D-3 方案 B 之前：只有错误码/错误类型/stopped 的备注才会被保留，
        # 纯文字说明全部丢弃。现在带白名单 message 的备注也能落库。
        if code is None and safe_type is None and not stopped and message is None:
            continue
        fields = dict(stage=stage, at=note.get("at"), message=message,
                      message_omitted=message_omitted, error_code=safe_code,
                      error_type=safe_type, stopped=stopped,
                      error_code_omitted=code is not None and safe_code is None)
        try:
            projected = RunLogNote(**fields)
        except ValidationError:
            # 无法解析的来源时间保持未知，不用当前时间补造。
            fields["at"] = None
            projected = RunLogNote(**fields)
        result.append(projected)
    return result


def export_run_log(log: AgentRunLog, *, profile: Literal["current", "a_22803a1", "legacy"] = "current") -> dict:
    """显式导出兼容视图；旧 profile 不含新增字段，不代表完整审计载荷。"""
    if profile not in ("current", "a_22803a1", "legacy"):
        raise ValueError("未知的 RunLog 导出 profile")
    exclude = {"notes"} if profile == "a_22803a1" else set()
    if profile == "legacy":
        exclude = {"notes", "perception"}
    if profile != "current":
        exclude.update({"sources", "original_batch", "action_batches"})
    return log.model_dump(mode="json", exclude=exclude)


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
    boundary = MockBoundary() if ctx.is_mock else MockBoundary(
        probe=False, metric=False, llm=False, dataset=False, persistence=False, note="",
    )
    sources = ctx.sources
    if sources is not None and not ctx.budget.llm_calls:
        sources = sources.model_copy(update={"llm": "not_used"})
    if sources is not None:
        boundary = MockBoundary(
            llm=sources.llm != "online",
            probe=sources.probe == "mock",
            metric=sources.metric == "mock",
            dataset=sources.dataset == "mock",
            persistence=sources.persistence == "memory",
            note="依赖来源见 sources；不是正式评测结果",
        )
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
        sources=sources,
        original_batch=ctx.original_batch,
        action_batches=list(ctx.action_batches),
        mock_boundary=boundary,
        rules_version=rules_version,
        perception=ctx.perception.model_copy(deep=True) if ctx.perception is not None else None,
        notes=_log_notes(ctx),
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
        if persisted.model_dump(mode="json") != log.model_dump(mode="json"):
            raise RuntimeError(f"运行记录回读内容不一致: {log.run_id}")
        return persisted


class UnloggedRun:
    """事件已提交、但对应运行没有可回读的运行记录。"""

    def __init__(self, incident_id: str, run_id: str, current_status: str) -> None:
        self.incident_id = incident_id
        self.run_id = run_id
        self.current_status = current_status

    def to_dict(self) -> dict[str, str]:
        return {
            "incident_id": self.incident_id,
            "run_id": self.run_id,
            "current_status": self.current_status,
        }

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"UnloggedRun({self.incident_id!r}, {self.run_id!r})"


class IncidentRunLogReconciler:
    """Incident 已提交而运行记录缺失时的对账（OPEN-04，策略 S1）。

    为什么不回滚事件：Incident 是**已经发生的业务事实**（指标确已劣化），回滚它等于抹掉
    真实信号；而 RunLog 是审计留痕，缺一条可以补记。两者**不能互相改写**，只能核对。

    对账口径：以事件存储的观察序列为准（``run_ids`` 是每次「感知提交成功」的追加记录），
    逐条检查是否存在可回读的运行记录；缺失者输出 ``UnloggedRun``，由调用方补记或告警。
    **本类只读不写**：不修改事件、不伪造运行记录。
    """

    def __init__(self, incident_store: Any, run_log_store: RunLogStore) -> None:
        self.incident_store = incident_store
        self.run_log_store = run_log_store

    def reconcile(self, incident_id: str) -> list[UnloggedRun]:
        incident = self.incident_store.get(incident_id)
        if incident is None:
            raise ValueError(f"事件 {incident_id} 不存在，无法对账")
        status = getattr(incident.status, "value", str(incident.status))
        missing: list[UnloggedRun] = []
        for run_id in self.incident_store.run_ids(incident_id):
            if self.run_log_store.get(run_id) is None:
                missing.append(UnloggedRun(incident_id, run_id, status))
        return missing


__all__ = [
    "IncidentRunLogReconciler",
    "PerceptionCaptureError",
    "RunLogWriter",
    "UnloggedRun",
    "build_run_log",
    "capture_perception",
    "export_run_log",
]
