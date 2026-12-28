"""规划阶段的 Prompt 构造与受控上下文装载。

设计依据(方案 v3.1):

- §3.1/§3.2.1:规划者输入只包含 ``Incident``、可用工具及参数 Schema、能力约束、预算,
  不接收金标原文、被测系统数据库连接、API Key 等敏感信息。
- §3.4.1:计划必须表达"查什么、用什么工具、预期证据、何时停止"。
- §3.6.1:计划修正时,把**上一次计划 + 结构化校验错误 + 需要修正的字段**回传给模型。
- §3.2.2:再规划必须避免无理由重复已完成的步骤、不得删除必需检查。

本模块只做**字符串拼装与受控数据提取**,不做任何判断:合法与否由 ``PlanValidator`` 决定。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from openkb_eval.agent_core.models import Incident, ToolSpec
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.metric_ids import KNOWN_METRICS, describe

#: 规划者系统提示词。只声明职责与硬约束,不掺入具体事件数据。
PLANNING_SYSTEM_PROMPT = """你是 OpenKB-Eval 的评测任务规划者(Planner)。

职责:根据本轮 Incident(指标劣化事件)、可用诊断工具与预算约束,制定一个可执行的取证计划 EvalRecipe。

硬性约束:
1. 你只能输出 EvalRecipe,不能执行工具、不能修改数据、不能改变被测系统状态。
2. 每一步只能使用"可用工具清单"里的工具,参数必须符合该工具给出的 JSON Schema,不得增加未声明的参数。
3. 每一步必须说明 purpose(为什么做)、expected_evidence(预期拿到什么证据)、stop_condition(什么时候停止)。
4. 不得输出针对评测器自身(校准、策略、用例库)的改进,不得建议修改正式指标、金标准或验收阈值。
5. 需要更多证据时,只能写进计划的取证步骤,不得虚构证据或结论。
6. metric.run 必须使用规范指标编码,其 dataset_version 必须与本计划的 dataset_refs 一致。
7. 采样已由运行配置显式给定(策略/数量)时,sampling_intent.stratification 必须为空数组,
   sample_size 只能等于该数量或不填;不要用分层说明替代可执行采样配置。
   特别注意:当计划同时包含多个规模不同的数据集(例如主查集与对照集)时,
   sampling_intent.sample_size 必须为 null,由运行配置按各数据集的全量规模自动推断,
   严禁填写某个单一数据集的用例数,否则会与其它数据集的采样数量冲突而被校验拒绝。
8. 只输出一个 JSON 对象:不要 Markdown 代码围栏,不要 JSON 以外的任何解释文字。"""

#: 计划修正时追加的提示词。强调"修订"而不是"重写一套无关计划"。
PLANNING_REVISION_PROMPT = """上一版计划未通过确定性校验。请**在上一版计划基础上修订**:
- 只修改报错指出的字段或步骤;
- 不得删除未报错且必要的取证步骤;
- 不得新增报错中未建议的工具或扩大工具权限;
- 修订后仍必须满足全部硬性约束,并输出完整 JSON 对象(不是补丁)。"""

#: 直接写进 Prompt 的 EvalRecipe 结构说明(与 ``core/models.py`` 保持逐字段一致)。
RECIPE_SCHEMA_GUIDE: dict[str, Any] = {
    "recipe_id": "string, 计划编号, 需唯一",
    "incident_ref": "string, 必须等于下方 Incident 的 incident_id",
    "intent": "string, 本次调查目标(一句话)",
    "steps": [
        {
            "step_id": "integer, 从 1 开始且唯一",
            "tool": "string, 必须是可用工具清单中的名字",
            "params": "object, 必须符合该工具的 params_schema",
            "purpose": "string, 非空",
            "expected_evidence": "string, 非空",
            "stop_condition": "string, 非空",
            "check_ref": "string, 可为空；补查步骤须引用【待补查任务】里的有效 check_id，常规取证步骤为空",
        }
    ],
    "dataset_refs": [
        {"dataset_id": "string", "dataset_version": "string"},
    ],
    "sampling_intent": {
        "sample_size": "integer 或 null；计划含多个不同规模数据集(主查+对照)时必须为 null，由运行配置按全量推断；仅单一数据集时才可填该集用例数",
        "stratification": "string 数组；本轮已配置显式采样策略时须为空数组 []",
        "rationale": "string",
    },
    "execution_policy_ref": "string, 可为空",
    "rationale": "string, 选择这些取证步骤的理由",
}

#: 即使工具清单里出现,也不允许写进计划的工具前缀(与 ``PlanValidator`` 的禁止动作一致)。
#:
#: 只包含设计方案明确「不提供」的能力：写正式指标、写数据集、覆盖正式报告。
#: **``probe.inject`` 不在此列**——它属于可调用工具，受授权约束而非禁止
#: （依据 REQ-SEC-03「默认关闭、授权测试环境可开」、设计方案 §8.2.2 / PL-07）。
FORBIDDEN_TOOL_PREFIXES = ("metric.write", "dataset.write", "report.override")


def incident_view(incident: Incident) -> dict[str, Any]:
    """Planner 可见的 Incident 视图。

    只给判断所必需的事实(§3.2.1):不含金标、不含被测系统内部数据。
    """
    return {
        "incident_id": incident.incident_id,
        "target_id": incident.target_id,
        "trigger_type": incident.trigger_type.value,
        "triggered_at": incident.triggered_at.isoformat(),
        "metric_ids": list(incident.metric_ids),
        "dataset_versions": list(incident.dataset_versions),
        "rule_refs": list(incident.rule_refs),
        "summary": incident.summary,
        "metric_window": [
            {
                "metric_id": entry.metric_id,
                "dataset_version": entry.dataset_version,
                "points": [
                    {"period": p.period, "value": p.value, "sample_size": p.sample_size}
                    for p in entry.points
                ],
            }
            for entry in incident.metric_window
        ],
    }


def tool_view(spec: ToolSpec) -> dict[str, Any]:
    """Planner 可见的工具说明:参数 Schema、副作用、是否可执行。

    禁止动作不进 ``allowed_tools``;但仍在 ``forbidden_tools`` 里显式说明"为什么不能用",
    避免模型反复尝试被硬性拒绝的工具。
    """
    return {
        "name": spec.name,
        "layer": spec.layer.value,
        "params_schema": spec.params_schema,
        "side_effects": spec.side_effects.value,
        "requires_credentials": spec.requires_credentials,
        "requires_operation_auth": spec.requires_operation_auth,
        "idempotent": spec.idempotent,
    }


def is_plan_tool_allowed(
    name: str, forbidden_prefixes: Sequence[str] = FORBIDDEN_TOOL_PREFIXES
) -> bool:
    return not name.startswith(tuple(forbidden_prefixes))


def budget_view(budget: BudgetLedger) -> dict[str, Any]:
    """预算视图:只暴露 Planner 需要知道的用量与上限,不暴露内部方法。"""
    return {
        "llm_call_limit": budget.llm_call_limit,
        "llm_calls_used": budget.llm_calls,
        "llm_calls_remaining": (
            None if budget.llm_call_limit <= 0 else max(0, budget.llm_call_limit - budget.llm_calls)
        ),
        "plan_validation_limit": budget.plan_validation_limit,
        "plan_validations_used": budget.plan_validations,
    }


def total_steps_hint(budget: BudgetLedger) -> str:
    if budget.llm_call_limit <= 0:
        return "本次运行未设置 LLM 调用上限;请用尽可能少的步骤取得足以判断的证据。"
    remaining = max(0, budget.llm_call_limit - budget.llm_calls)
    return (
        f"本循环 LLM 调用上限 {budget.llm_call_limit} 次,已用 {budget.llm_calls} 次,"
        f"剩余 {remaining} 次;计划本身不消耗 LLM 预算,但后续修订会。"
    )


def build_user_prompt(
    *,
    incident: Incident,
    tool_specs: list[ToolSpec],
    capability_summary: dict[str, str],
    budget: BudgetLedger,
    correction_context: dict[str, Any] | None = None,
    forbidden_prefixes: Sequence[str] = FORBIDDEN_TOOL_PREFIXES,
    dataset_options: list[dict[str, Any]] | None = None,
    history: list[dict[str, Any]] | None = None,
    round_no: int | None = None,
    max_rounds: int | None = None,
    trigger_level: str | None = None,
    unavailable: list[dict[str, Any]] | None = None,
    check_tasks: list[dict[str, Any]] | None = None,
    history_actions: list[dict[str, Any]] | None = None,
) -> str:
    """拼装一条 user 消息(纯文本 + JSON 块)。

    ``correction_context`` 非空时表示这是**计划修正**请求,包含上一版计划与结构化错误。
    ``forbidden_prefixes`` 来自配置 ``planning.forbidden_tool_prefixes``。
    ``history`` 为多轮诊断时的历史轮次视图（历史行动/归因假设/补查建议/历史证据），
    供后续轮次规划读取已查过什么、还缺什么、下一步查什么。
    """
    allowed = [spec for spec in tool_specs if is_plan_tool_allowed(spec.name, forbidden_prefixes)]
    forbidden = sorted(
        {
            spec.name for spec in tool_specs
            if not is_plan_tool_allowed(spec.name, forbidden_prefixes)
        }
        | set(forbidden_prefixes)
    )

    sections = [
        "【Incident】\n" + _json(incident_view(incident)),
        "【可用工具】\n" + _json([tool_view(spec) for spec in allowed]),
        "【本期禁止使用的工具】\n"
        + _json(forbidden)
        + "\n说明:这些名称(含前缀)一律不得写进 steps[].tool,写了会被确定性校验直接拒绝。",
        "【能力约束】\n" + _json(capability_summary or {}),
        "【可引用数据集】\n" + _json(dataset_options or []),
        "【指标适用题库】metric.run 只能对下列指标各自绑定的题库执行；"
        "不得对某指标未绑定的题库跑该指标，否则会被确定性校验拒绝：\n"
        + _json(metric_scope_view()),
        "【预算约束】\n" + _json(budget_view(budget)) + "\n" + total_steps_hint(budget),
        "【输出要求】只返回一个 EvalRecipe JSON 对象,字段如下:\n" + _json(RECIPE_SCHEMA_GUIDE),
    ]
    if round_no is not None:
        sections.append(f"【当前轮次】这是第 {round_no} 轮诊断计划。")
    if max_rounds is not None or trigger_level is not None:
        sections.append(
            "【运行信息】\n"
            + _json({
                "max_rounds": max_rounds,
                "trigger_level": trigger_level,
            })
        )
    if unavailable:
        sections.append("【不可获得信息】\n" + _json(unavailable))
    if check_tasks:
        sections.append(
            "【待补查任务】上一轮归因提出的有效补查任务；补查步骤必须在 steps[].check_ref "
            "中引用其 check_id（一个任务可关联多个步骤；常规取证步骤 check_ref 留空）。"
            "任务只给 target/expected_evidence（调查目标），具体工具与参数由你自行选择：\n"
            + _json(check_tasks)
        )
    if history_actions:
        sections.append(
            "【历史动作】本次运行已执行过的动作（action_key 由工具+规范化参数派生，"
            "不含轮次/步骤/补查编号）。**不得原样重复已成功执行（status=OK）的相同动作**"
            "（会被确定性校验拒绝）；若历史为 FAILED/NOT_SUPPORTED 可按既有规则重试或换参数；"
            "合法复测/重新采样请使用不同参数：\n" + _json(history_actions)
        )
    if history:
        history_text = _json(history)
        if check_tasks:
            history_text += (
                "\n\n本轮必须针对【待补查任务】的 target 取证，并在对应 steps[].check_ref "
                "填写有效 check_id；未引用或引用非法 id 会被确定性校验拒绝。"
            )
        sections.append("【诊断历史】\n" + history_text)
    if correction_context is not None:
        sections.append(
            "【上一版计划未通过校验】请按 PLANNING_REVISION 要求修订。\n"
            "上一版计划:\n"
            + _json(correction_context.get("previous_recipe", {}))
            + "\n校验错误(必须逐条处理):\n"
            + _json(correction_context.get("errors", []))
            + "\n需要修正的字段:\n"
            + _json(correction_context.get("corrections", []))
            + "\n必须保留的限制条件:\n"
            + _json(
                {
                    "incident_id": incident.incident_id,
                    "allowed_tools": [spec.name for spec in allowed],
                    "forbidden_tools": forbidden,
                }
            )
        )
    return "\n\n".join(sections)


def metric_scope_view() -> list[dict[str, Any]]:
    """指标 → 适用题库的约束视图（供规划提示词显式告知模型，避免越界跑指标）。

    只列出 ``datasets`` 非空的指标；``metric.run`` 步骤的 ``dataset_version``
    必须落在这些适用题库内，否则会被确定性校验拒绝。
    """
    rows: list[dict[str, Any]] = []
    for alias in KNOWN_METRICS.values():
        if alias.datasets:
            rows.append(
                {
                    "metric_code": alias.code,
                    "applicable_datasets": list(alias.datasets),
                }
            )
    return rows


def correction_context_from(
    recipe: Any, errors: list[str], corrections: list[str]
) -> dict[str, Any]:
    """把上一版计划与校验结果收敛为下一次请求的反馈上下文。

    ``recipe`` 为 ``None`` 时(结构非法、未能解析成 EvalRecipe),反馈里只有错误本身。
    """
    return {
        "previous_recipe": recipe.model_dump(mode="json") if recipe is not None else {},
        "errors": list(errors),
        "corrections": list(corrections),
    }


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


__all__ = [
    "FORBIDDEN_TOOL_PREFIXES",
    "PLANNING_REVISION_PROMPT",
    "PLANNING_SYSTEM_PROMPT",
    "RECIPE_SCHEMA_GUIDE",
    "budget_view",
    "build_user_prompt",
    "correction_context_from",
    "incident_view",
    "is_plan_tool_allowed",
    "metric_scope_view",
    "tool_view",
    "total_steps_hint",
]
