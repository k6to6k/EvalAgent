"""A2-1 上下文构建器（ContextBuilder）。

统一读取、筛选、组织及长度控制，为规划与归因阶段提供**跨轮历史上下文**。
依据项目记录《开发掌握 4.1.3 上下文契约 v1.0》。

设计边界：
- 只读 ``RunContext``，不写业务数据、不调用 LLM、不负责调度。
- 输出普通字典，复用现有业务模型字段，不新增独立数据模型。
- 跨轮证据在**视图层**加 ``round`` 维度（``evidence_id`` 显示为 ``r{round}-EV-xx``），
  **不改** ``EvidenceRef.evidence_id``，因此 ``RunContext.evidence_digest()``
  的判新逻辑不受轮次编号影响。
- 长度控制为确定性截断，不引入语义压缩或向量记忆。

字段语义（A2-1 决策）：
- 行动阶段记录**事实**（``summary`` / ``locator``），归因阶段判断证据支持/反驳假设；
  历史视图不再把计划预期 ``expected_evidence`` 冒充为实际证据的支持结论。
"""

from __future__ import annotations

import json
from typing import Any

from openkb_eval.agent_core.models import EvidenceRef
from openkb_eval.evolve.context import RunContext, RoundRecord

# ---------------------------------------------------------------------------
# 长度控制常量（确定性，防止历史无界累积）
# ---------------------------------------------------------------------------

MAX_HISTORY_ROUNDS = 8
MAX_ACTIONS_PER_ROUND = 30
MAX_EVIDENCE_PER_ROUND = 30
MAX_SUMMARY_CHARS = 200
MAX_MISSING_EVIDENCE = 10
MAX_PROPOSED_CHECKS = 10


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _incident_ref(record: RoundRecord) -> str:
    if record.recipe is not None and record.recipe.incident_ref:
        return record.recipe.incident_ref
    if record.attribution_output is not None and record.attribution_output.attribution is not None:
        return record.attribution_output.attribution.incident_ref
    return ""


def _actions_view(record: RoundRecord) -> list[dict[str, Any]]:
    """历史轮次的行动视图：合并 ``RecipeStep``（params/purpose）与
    ``StepResult``（status/evidence_refs/error），补齐契约要求的 params/purpose。"""
    steps = (
        {s.step_id: s for s in record.recipe.steps}
        if record.recipe is not None else {}
    )
    results = (
        {r.step_id: r for r in record.action_report.steps}
        if record.action_report is not None else {}
    )
    actions: list[dict[str, Any]] = []
    for step_id in sorted(set(steps) | set(results)):
        step = steps.get(step_id)
        result = results.get(step_id)
        actions.append({
            "step_id": step_id,
            "tool": step.tool if step is not None else (result.tool if result is not None else ""),
            "params": dict(step.params) if step is not None else {},
            "purpose": step.purpose if step is not None else "",
            "status": result.status.value if result is not None else "UNKNOWN",
            "evidence_refs": list(result.evidence_refs) if result is not None else [],
            "error_code": result.error_code if result is not None else None,
            "error_message": result.error_message if result is not None else None,
            "is_mock": result.is_mock if result is not None else True,
        })
    return actions[:MAX_ACTIONS_PER_ROUND]


def _round_evidence_view(record: RoundRecord) -> list[dict[str, Any]]:
    """历史轮次证据视图：加 ``round`` 维度，``evidence_id`` 显示为 ``r{round}-EV-xx``。

    只保留事实字段（summary/locator），不含计划预期；跨轮唯一标识靠 ``round`` 区分。
    """
    evidence = record.action_report.evidence if record.action_report is not None else []
    return [
        {
            "evidence_id": f"r{record.round}-{e.evidence_id}",
            "round": record.round,
            "source": e.source.value,
            "locator": e.locator,
            "produced_by_step": e.produced_by_step,
            "summary": _truncate(e.summary, MAX_SUMMARY_CHARS),
            "is_mock": e.is_mock,
        }
        for e in evidence[:MAX_EVIDENCE_PER_ROUND]
    ]


def _attribution_view(record: RoundRecord) -> dict[str, Any] | None:
    if record.attribution_output is None or record.attribution_output.attribution is None:
        return None
    a = record.attribution_output.attribution
    return {
        "status": a.status.value,
        "root_cause_class": a.root_cause_class.value if a.root_cause_class is not None else None,
        "hypothesis": a.hypothesis,
        "evidence_chain": [e.evidence_id for e in a.evidence_chain],
        "contradicting_evidence": list(a.contradicting_evidence),
        "missing_evidence": [m for m in a.missing_evidence[:MAX_MISSING_EVIDENCE]],
        "confidence_note": a.confidence_note,
        "needs_further_probe": a.needs_further_probe,
        "proposed_checks": [c for c in a.proposed_checks[:MAX_PROPOSED_CHECKS]],
        "source_run_ids": list(a.source_run_ids),
    }


def _parse_check_tasks(record: RoundRecord) -> list[dict[str, Any]]:
    """解析历史轮的补查任务（``proposed_checks`` JSON 字符串 → 结构化对象）。

    只返回含 ``check_id`` 与 ``target`` 的有效任务；旧自由文本 / 非法 JSON 忽略
    （不作为有效取证任务，契约 4.1.4）。
    """
    raw_checks: Any = tuple(getattr(record, "proposed_checks", ()) or ())
    if not raw_checks and record.attribution_output is not None and record.attribution_output.attribution is not None:
        raw_checks = tuple(record.attribution_output.attribution.proposed_checks)
    tasks: list[dict[str, Any]] = []
    for raw in list(raw_checks)[:MAX_PROPOSED_CHECKS]:
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict) and obj.get("check_id") and obj.get("target"):
            tasks.append({
                "check_id": obj.get("check_id"),
                "target": obj.get("target"),
                "expected_evidence": obj.get("expected_evidence"),
                "tool": obj.get("tool"),
            })
    return tasks


def build_pending_check_tasks(ctx: RunContext) -> list[dict[str, Any]]:
    """当前运行尚未完成的补查任务（供规划读取；取最近一轮提出的有效任务）。

    只回传「上一轮提出、本轮需要响应」的任务；更早轮次的已完成任务不在待办范围。
    """
    if not ctx.history:
        return []
    return _parse_check_tasks(ctx.history[-1])


def build_check_feedback(ctx: RunContext) -> list[dict[str, Any]]:
    """补查任务执行反馈视图（任务 → 步骤 → 实际执行结果 → 证据），供归因模型判断。

    契约 4.1.4 ④ 的四层含义（Python 只给事实，是否「满足目标」由归因 LLM 判断）：
    - ``planned``：本轮计划是否有步骤引用该 check_id；
    - ``attempted``：对应步骤有实际执行结果且非预算跳过；
    - ``evidence_gained``：实际返回并存在可核验的证据引用；
    - ``satisfied``：由归因 LLM 依据实际证据判断（本视图不填）。
    """
    if not ctx.history or ctx.recipe is None:
        return []
    tasks = _parse_check_tasks(ctx.history[-1])
    if not tasks:
        return []
    steps = ctx.recipe.steps
    results = (
        {r.step_id: r for r in ctx.action_report.steps}
        if ctx.action_report is not None else {}
    )
    # A2-3 收尾：证据引用必须能实际回查（在 action_report.evidence 里存在），
    # 且属于对应步骤（produced_by_step == step_id），否则不算「获得证据」。
    evidence_by_id = {
        e.evidence_id: e
        for e in (ctx.action_report.evidence if ctx.action_report is not None else [])
    }
    out: list[dict[str, Any]] = []
    for task in tasks:
        cid = str(task.get("check_id"))
        related = [s for s in steps if s.check_ref == cid]
        attempts: list[dict[str, Any]] = []
        for step in related:
            result = results.get(step.step_id)
            raw_refs = list(result.evidence_refs) if result is not None else []
            valid_refs = [
                ref for ref in raw_refs
                if ref in evidence_by_id and evidence_by_id[ref].produced_by_step == step.step_id
            ]
            attempts.append({
                "step_id": step.step_id,
                "tool": step.tool,
                "status": result.status.value if result is not None else "NOT_EXECUTED",
                "evidence_refs": raw_refs,
                "valid_evidence_refs": valid_refs,
                "error_code": result.error_code if result is not None else None,
                "error_message": result.error_message if result is not None else None,
            })
        out.append({
            "check_id": cid,
            "target": task.get("target"),
            "expected_evidence": task.get("expected_evidence"),
            "planned": bool(related),
            "attempted": any(
                a["status"] not in ("SKIPPED_BY_BUDGET", "NOT_EXECUTED") for a in attempts
            ),
            "evidence_gained": any(a["valid_evidence_refs"] for a in attempts),
            "attempts": attempts,
        })
    return out


def build_history_view(ctx: RunContext) -> list[dict[str, Any]]:
    """历史轮次视图（契约 ④ 共享复合字段）。

    只取已完成轮次（``attribution_status`` 非空），供规划与归因共用。
    """
    view: list[dict[str, Any]] = []
    for record in ctx.history:
        if not record.attribution_status:
            continue
        view.append({
            "round": record.round,
            "incident_ref": _incident_ref(record),
            "recipe_id": record.plan_ref,
            "actions": _actions_view(record),
            "evidence_refs": list(record.evidence_ids),
            "evidence": _round_evidence_view(record),
            "attribution": _attribution_view(record),
        })
    return view[-MAX_HISTORY_ROUNDS:]


def build_evidence_index(ctx: RunContext) -> dict[str, EvidenceRef]:
    """跨轮证据索引：引用 ID → 证据对象（供归因校验与进化校验回指跨轮证据）。

    - 当前轮证据用 ``EV-xx``（无前缀）。
    - 历史轮证据用 ``r{round}-EV-xx``。
    """
    index: dict[str, EvidenceRef] = {}
    if ctx.action_report is not None:
        for e in ctx.action_report.evidence:
            index[e.evidence_id] = e
    for record in ctx.history:
        if record.action_report is None:
            continue
        for e in record.action_report.evidence:
            index[f"r{record.round}-{e.evidence_id}"] = e
    return index


def build_history_incident_refs(ctx: RunContext) -> dict[int, str]:
    """历史轮 ``round → incident_ref``（用于跨轮证据范围校验）。"""
    refs: dict[int, str] = {}
    for record in ctx.history:
        ref = _incident_ref(record)
        if ref:
            refs[record.round] = ref
    return refs


def build_planning_context(ctx: RunContext) -> dict[str, Any]:
    """规划阶段上下文（契约 ① 公共 + ② 规划专属的增量部分）。

    只产出**缺失**的历史维度；``incident`` / 工具 / 预算 / 数据集等仍由
    ``planning_prompt.build_user_prompt`` 负责，避免重复。
    """
    return {
        "run_id": ctx.run_id,
        "round": ctx.round,
        "max_rounds": ctx.max_rounds,
        "trigger_level": _trigger_level_value(ctx),
        "history": build_history_view(ctx),
        "history_actions": ctx.build_history_actions(),
        "check_tasks": build_pending_check_tasks(ctx),
        "unavailable": [
            _unavailable_item("evaluation_details", "规划阶段不注入逐题明细（归因阶段按需）"),
        ],
    }


def build_attribution_context(
    ctx: RunContext,
    *,
    state_meta: dict[str, Any] | None = None,
    evaluation_details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """归因阶段上下文（契约 ① 公共 + ③ 归因专属的增量部分）。

    :param state_meta: 目标 ID / 状态来源 / 状态版本（``attribution_state_from_catalog`` 产物）。
    :param evaluation_details: 已确认可获得的逐题结果；``None`` 表示当前未提供。
    """
    unavailable: list[dict[str, Any]] = []
    if state_meta is None:
        unavailable.append(_unavailable_item("state_meta", "目标未提供可读配置状态来源/版本"))
    if not evaluation_details:
        unavailable.append(_unavailable_item(
            "evaluation_details",
            "逐题判定数据未同步：评测侧同步链路不投影 case_result（共享库 case_result 为空），"
            "当前无逐题命中/未命中明细可注入",
        ))

    return {
        "run_id": ctx.run_id,
        "round": ctx.round,
        "max_rounds": ctx.max_rounds,
        "trigger_level": _trigger_level_value(ctx),
        "history": build_history_view(ctx),
        "evidence_index_ids": sorted(build_evidence_index(ctx)),
        "check_feedback": build_check_feedback(ctx),
        "state_meta": state_meta,
        "evaluation_details": evaluation_details or [],
        "unavailable": unavailable,
    }


def _unavailable_item(field: str, reason: str) -> dict[str, str]:
    return {"field": field, "reason": reason}


def _trigger_level_value(ctx: RunContext) -> str:
    """触发级别：枚举取 ``.value``，兼容测试里传字符串的场景。"""
    return str(getattr(ctx.trigger_level, "value", ctx.trigger_level))


__all__ = [
    "MAX_HISTORY_ROUNDS",
    "build_attribution_context",
    "build_evidence_index",
    "build_history_incident_refs",
    "build_history_view",
    "build_planning_context",
]
