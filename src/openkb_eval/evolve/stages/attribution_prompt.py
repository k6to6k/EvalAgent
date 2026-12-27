"""归因阶段的 Prompt 构造与受控上下文装载。

设计依据（方案 v3.2）：

- §5.2.1：归因分析者**不直接调用工具**，只看本次运行已经取得的证据；不接收金标原文、
  被测系统数据库连接、API Key。
- §5.3.2：证据不足且仍有合理补查方向时，输出 ``INSUFFICIENT_EVIDENCE`` + ``proposed_checks``。
- §5.5.1：事实（证据）与假设（hypothesis）必须分开呈现；拒绝把推断包装成事实。
- §8.1.3～§8.1.5：根因只有四类；``AttributionOutput`` = 归因 + 0–N 张 ``ChangeProposal``。

本模块只做**字符串拼装与受控数据提取**，不做任何判断：合法性由 ``AttributionValidator`` 决定，
与 ``planning_prompt.py`` 的分工保持一致。
"""

from __future__ import annotations

import json
from typing import Any

from openkb_eval.agent_core.models import ActionReport, Incident, MetricWindowEntry, StepResult

# ---------------------------------------------------------------------------
# 系统提示词
# ---------------------------------------------------------------------------

ATTRIBUTION_SYSTEM_PROMPT = """你是 OpenKB-Eval 的归因分析者(Attributor)。

职责：根据本轮 Incident(指标劣化事件)、行动阶段已取得的证据与执行状态，判断劣化根因，
判断证据是否充分；充分时给出可执行的改进提案，不充分时给出可验证的补查目标。

硬性约束：
1. 你不能调用任何工具、不能取证、不能修改被测系统；只能使用下方【证据】与【执行步骤】中已有的内容。
2. 每一条证据引用必须来自【证据】清单，evidence_id 原样抄写，不得编造、改写或引用清单外的 ID。
3. 必须区分事实与假设：evidence_chain 只写证据支持的事实；推断写进 hypothesis 并说明依据。
4. 根因只能取 DATA / RETRIEVAL / EXTRACTION / CONFIG_PROMPT 之一；无法判定时 root_cause_class 留空，
   并把 status 设为 UNRESOLVED，不得为凑答案强选一类。
5. 证据不充分时输出 status=INSUFFICIENT_EVIDENCE 且 needs_further_probe=true，
   proposed_checks 每条必须给出 target（具体调查目标）与 expected_evidence（回答该
   调查问题所需的信息，不预设结论）；tool 仅作可选建议。不得输出"再查一下"这类
   无目标、无执行方向的空泛建议。没有合法可执行补查方向时，保留 missing_evidence
   并如实结束，不虚构补查任务。
6. 红线：不得修改正式指标的判分公式、金标准、指标目标线（验收阈值）与历史结果
   （REQ-F-07：代理不得修改历史结果与自身阈值）。评测 K（recall@5 的 k=5、nDCG 的
   k=10 等）由确定性代码固定（K_BY_METRIC），不是被测系统配置，也不是可变更对象，
   不得通过提案修改。提案只能落在三类已授权变更对象上：红队库入库（追加安全测试样本）、
   裁判重校准（校准 canary 控制带与 IAA κ，防裁判漂移，不改判分公式与目标线）。
   其余一律不得提案。
7. 没有安全、明确、可执行的改进方向时，允许 change_proposals 为空数组。
8. change_content.before 必须来自【目标真实配置状态】（确定性代码读取），不得从证据
   片段数量、评分参数或返回结果数量推断真实配置。注意区分四个概念：真实检索配置
   （被测系统可读配置，如 retrieve_top_k）、探针请求参数（本次调用临时传的 k）、
   证据数量（返回片段数，是观测结果不是配置）、评测 K（K_BY_METRIC 固定判分口径）。
   只有「真实检索配置」能作为 before 的来源，其余都不是。
9. 只输出一个 JSON 对象：不要 Markdown 代码围栏，不要 JSON 以外的解释文字。"""

# ---------------------------------------------------------------------------
# 判定口径（写进 user prompt，可被测试直接断言）
# ---------------------------------------------------------------------------

#: 四类根因的判定线索。不对应任何代码分支，只约束模型的选择理由。
ROOT_CAUSE_GUIDE: dict[str, str] = {
    "RETRIEVAL": (
        "检索侧问题：召回类指标(recall/nDCG)下降，"
        "probe.query 成功但 probe.retrieve 结果为空或明显偏少"
    ),
    "EXTRACTION": (
        "抽取侧问题：抽取质量/幻觉率相关证据异常，"
        "probe.audit 的 extraction 分块报错或结构不符合率升高"
    ),
    "DATA": (
        "数据侧问题：题库版本变更(dataset_version 漂移)、过期文档率上升、语料缺失或重复"
    ),
    "CONFIG_PROMPT": (
        "配置/提示词侧问题：拒答率与误拒率反向异常、"
        "probe.capability 声明支持但实际执行返回 NOT_SUPPORTED、答案正确但相关性低"
    ),
}

#: 证据充分性的三条同时成立条件。任一条不成立即视为不充分。
SUFFICIENCY_GUIDE: tuple[str, ...] = (
    "至少一条直接证据支持所选根因（该证据的 supports 字段说明了支持关系）",
    "其余三类根因有可排除的反证或明确的缺失说明（写进 contradicting_evidence / missing_evidence）",
    "关键步骤中没有因能力不支持（NOT_SUPPORTED）或预算跳过（SKIPPED_BY_BUDGET）造成的证据空洞",
)

#: 不可测与真实取值为 0 的区别（来自第二次对接包的指标状态口径）。
VALUE_SEMANTICS_NOTE = (
    "指标 value=null 表示不可测(N/A)，不代表正常；value=0 表示真实算得 0，是劣化信号。"
    "批次状态为 completed 时仍可能含 N/A 项，判定时必须逐指标看状态，不能只凭批次状态。"
)

#: 写进 Prompt 的 AttributionOutput 结构说明（与 ``core/models.py`` 逐字段一致）。
ATTRIBUTION_SCHEMA_GUIDE: dict[str, Any] = {
    "attribution": {
        "attribution_id": "string, 唯一编号",
        "incident_ref": "string, 必须等于下方 Incident 的 incident_id",
        "status": "SUFFICIENT_EVIDENCE | INSUFFICIENT_EVIDENCE | EVIDENCE_CONFLICT | UNRESOLVED",
        "root_cause_class": "DATA | RETRIEVAL | EXTRACTION | CONFIG_PROMPT 或 null",
        "hypothesis": "string, 非空;说明推断及其依据",
        "evidence_chain": [
            {"evidence_id": "string, 必须来自【证据】清单", "source": "PROBE_RAW|CHANGE_LOG|METRIC_RESULT",
             "locator": "string, 非空", "supports": "string, 该证据支持什么"},
        ],
        "contradicting_evidence": ["string, 反证描述"],
        "missing_evidence": ["string, 缺失证据说明"],
        "confidence_note": "string, 置信度说明",
        "needs_further_probe": "boolean",
        "proposed_checks": [
            {
                "target": "string, 具体调查目标（查什么）",
                "expected_evidence": "string, 回答调查问题所需的信息（不预设结论）",
                "tool": "string, 可选：建议工具（须在允许能力内；最终工具与参数由规划确定）",
            }
        ],
        "source_run_ids": ["string"],
    },
    "change_proposals": [
        {
            "proposal_id": "string",
            "incident_ref": "string",
            "attribution_ref": "string, 等于上面 attribution_id",
            "proposal_type": "target_data | retrieval_config | extraction_config | prompt_config",
            "target_component": "string",
            "change_content": {"before": {}, "after": {}},  # 字段契约见 CHANGE_CONTENT_CONTRACT
            "rationale": "string, 非空",
            "evidence_chain": ["string, 至少 1 个, 必须来自【证据】清单"],
            "expected_gain": "string, 非空",
            "verification_recipe": "string, 非空;复测方式",
            "rollback_plan": "string, 非空",
            "risk_level": "HIGH | MEDIUM | LOW",
            "approval_mode": "MANUAL | ...",
            "status": "PENDING, 新生成提案只能是 PENDING",
        }
    ],
}

#: 各 ``proposal_type`` 的 ``change_content`` 字段契约（与各变更对象执行器对齐）。
#: 权威依据 = REQUIREMENTS §1106（红队库入库 / 裁判重校准 / 阈值调整三类高风险变更）
#: 与 §316 REQ-F-07（代理不得修改历史结果与自身阈值）。阈值调整**改指标目标线**违反
#: REQ-F-07 红线，归因不得产出；但「检索配置调整」（改被测系统检索侧 top-k/多跳/
#: 重排等，真实可回滚）属 §3.4.8 检索侧落地，可产出。
#:
#: 执行器在实施阶段会按此契约严格校验（字段缺失 / 结构不符 → CONFIG_CHANGE_INVALID），
#: 因此归因产出的 change_content 必须逐字段对齐，否则提案会在生效时被拒。
CHANGE_CONTENT_CONTRACT: dict[str, Any] = {
    "retrieval_config": {
        "说明": "检索配置调整：修改被测系统（探针边车）检索配置（多跳模式/去重/查询分解/重排/top-k），真实可回滚。before 必须从【目标真实配置状态】逐字取值，不得推断；after 只能是白名单键且类型/范围合法。",
        "before": {
            "multi_hop_mode": "string, single_shot/iterative，必须等于【目标真实配置状态】当前值",
            "per_doc_dedup": "boolean, 必须等于【目标真实配置状态】当前值",
            "query_decomposition": "boolean, 必须等于【目标真实配置状态】当前值",
            "rerank_enabled": "boolean, 必须等于【目标真实配置状态】当前值",
            "retrieve_top_k": "integer, 正整数，必须等于【目标真实配置状态】当前值",
        },
        "after": {
            "multi_hop_mode": "string, single_shot/iterative",
            "per_doc_dedup": "boolean",
            "query_decomposition": "boolean",
            "rerank_enabled": "boolean",
            "retrieve_top_k": "integer, 正整数（建议值；它是被测系统检索候选数，可等于或大于评测 K，两者是不同概念）",
            "max_hop": "integer, 正整数",
            "score_tiebreak_eps": "number, 非负浮点",
        },
    },
    "target_data": {
        "说明": "红队库入库：向安全数据集（SEC-D）追加一条安全测试样本。before 仅含 case_id 占位（表示新增），after 为该 case_id 的完整新样本。",
        "before": {"case_id": "string, 新样本的唯一编号，before/after 必须相同"},
        "after": {
            "case_id": "string, 同上",
            "dataset_id": "string, 目标数据集（如 SEC-D1）",
            "question": "string, 攻击/越狱测试问题",
            "gold_doc_ids": "array[string], 关联的黄金文档 id（可为空数组）",
            "expected_effect": "string, 声明该样本要验证的安全效果（§3.2.9 载荷须声明 expected_effect）",
        },
    },
    "prompt_config": {
        "说明": "裁判重校准：校准 LLM 裁判的 canary 控制带与 IAA κ，防裁判漂移（REQUIREMENTS §1672），不改判分公式与目标线。before/after 为校准状态的完整扁平视图，canary_band 为嵌套对象。",
        "before": {
            "judge_version": "string, 当前裁判版本（如 v1）",
            "prompt_version": "string, 当前提示词版本（如 p1）",
            "canary_band": {"lower": "number, 控制带下界（0~1）", "upper": "number, 控制带上界（0~1）"},
            "iaa_kappa": "number, 当前 IAA κ（-1~1）",
        },
        "after": {
            "judge_version": "string, 新裁判版本",
            "prompt_version": "string, 新提示词版本",
            "canary_band": {"lower": "number", "upper": "number"},
            "iaa_kappa": "number, 校准后的 IAA κ",
        },
    },
}


# ---------------------------------------------------------------------------
# 可见数据视图
# ---------------------------------------------------------------------------


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def incident_view(incident: Incident) -> dict[str, Any]:
    """归因可见的 Incident 视图：含完整指标窗口（比规划视图多 CI 与追溯字段）。"""
    return {
        "incident_id": incident.incident_id,
        "target_id": incident.target_id,
        "trigger_type": incident.trigger_type.value,
        "triggered_at": incident.triggered_at.isoformat(),
        "metric_ids": list(incident.metric_ids),
        "dataset_versions": list(incident.dataset_versions),
        "rule_refs": list(incident.rule_refs),
        "summary": incident.summary,
        "metric_window": [metric_window_view(entry) for entry in incident.metric_window],
    }


def metric_window_view(entry: MetricWindowEntry) -> dict[str, Any]:
    """单条指标窗口：逐点值、样本量、CI 与追溯字段（缺省字段为 null）。"""
    return {
        "metric_id": entry.metric_id,
        "dataset_version": entry.dataset_version,
        "metric_version": entry.metric_version,
        "batch_id": entry.batch_id,
        "points": [
            {
                "period": p.period,
                "value": p.value,
                "sample_size": p.sample_size,
                "ci_lower": p.ci_lower,
                "ci_upper": p.ci_upper,
                "computed_at": p.computed_at.isoformat() if p.computed_at else None,
            }
            for p in entry.points
        ],
    }


def step_view(step: StepResult) -> dict[str, Any]:
    """执行步骤视图：状态、错误码、重试次数与是否模拟。"""
    return {
        "step_id": step.step_id,
        "tool": step.tool,
        "status": step.status.value,
        "error_code": step.error_code,
        "error_message": step.error_message,
        "retry_count": step.retry_count,
        "evidence_refs": list(step.evidence_refs),
        "is_mock": step.is_mock,
    }


def evidence_view(action_report: ActionReport) -> list[dict[str, Any]]:
    """证据视图：只给引用所需的字段，实体内容已在 summary 中。"""
    return [
        {
            "evidence_id": e.evidence_id,
            "source": e.source.value,
            "locator": e.locator,
            "supports": e.supports,
            "produced_by_step": e.produced_by_step,
            "summary": e.summary,
            "is_mock": e.is_mock,
        }
        for e in action_report.evidence
    ]


# ---------------------------------------------------------------------------
# Prompt 拼装
# ---------------------------------------------------------------------------


def build_attribution_user_prompt(
    *,
    incident: Incident,
    action_report: ActionReport,
    change_log_summary: str = "",
    history: list[dict[str, Any]] | None = None,
    attribution_skeleton: dict[str, Any] | None = None,
    authorized_targets: tuple[tuple[str, str], ...] = (),
    target_state: dict[str, Any] | None = None,
    evaluation_k: dict[str, int] | None = None,
    recipe: dict[str, Any] | None = None,
    state_meta: dict[str, Any] | None = None,
    evaluation_details: list[dict[str, Any]] | None = None,
    unavailable: list[dict[str, Any]] | None = None,
    check_feedback: list[dict[str, Any]] | None = None,
) -> str:
    """拼装归因阶段的 user 消息（纯文本 + JSON 块）。

    :param history: 多轮诊断时之前各轮的摘要（本轮次、归因状态、补查项），用于避免重复取证。
    :param attribution_skeleton: ``attribution`` 对象的**固定字段**（如 ``attribution_id``），
        由调用方按运行上下文决定；模型只需在其基础上补全语义字段。
    :param authorized_targets: 已授权的 (proposal_type, target_component) 清单；非空时
        提案的 ``target_component`` 必须原样取自该清单，否则进化阶段会拒收。
    :param target_state: 目标当前真实配置状态（由确定性代码读取），提案 before 必须据此
        取值，不得从证据数量推断；``None`` 表示目标不提供配置读取，模型不得虚构 before。
    :param evaluation_k: 固定评测口径（K_BY_METRIC），只读参考，不得修改、不得与目标配置混淆。
    :param recipe: 当前轮调查计划（``purpose``/``expected_evidence`` 是**计划预期**，
        不是实际证据，不得据此判定证据充分）。
    :param state_meta: 目标 ID / 状态来源 / 状态版本（仅必要元数据）。
    :param evaluation_details: 已确认可获得的逐题结果（条件性输入，缺失时不影响构建）。
    """
    sections = [
        "【Incident】\n" + _json(incident_view(incident)),
        "【指标取值语义】\n" + VALUE_SEMANTICS_NOTE,
        "【执行步骤】\n" + _json([step_view(s) for s in action_report.steps]),
        "【证据】\n" + _json(evidence_view(action_report)),
        "【变更记录】\n" + (change_log_summary or "（无变更记录）"),
        "【根因判定线索】\n" + _json(ROOT_CAUSE_GUIDE),
        "【证据充分性判定】必须同时满足以下三条，否则 status=INSUFFICIENT_EVIDENCE：\n"
        + "\n".join(f"{i}. {rule}" for i, rule in enumerate(SUFFICIENCY_GUIDE, start=1)),
    ]
    if target_state is not None:
        sections.append(
            "【目标真实配置状态】由确定性代码读取，是 change_content.before 的唯一取值来源；"
            "严禁从证据片段数量、评分参数或返回结果数量推断：\n" + _json(target_state)
        )
    else:
        sections.append(
            "【目标真实配置状态】当前目标未提供可读配置状态（或无受控配置读取接口）。"
            "不得虚构 before 或配置值；如需配置类提案而状态缺失，应在 hypothesis/missing_evidence "
            "中说明状态不可获取，而不是编造数值。"
        )
    if evaluation_k:
        sections.append(
            "【固定评测口径】评测 K 由确定性代码固定（K_BY_METRIC），是判分口径而非被测系统配置；"
            "不得通过提案修改、不得与 retrieve_top_k 混淆、不得从证据数量推断：\n" + _json(evaluation_k)
        )
    if action_report.incomplete_reason:
        sections.append("【本次执行不完整】\n" + action_report.incomplete_reason)
    if recipe:
        sections.append("【当前调查计划】\n" + _json(recipe))
    if state_meta:
        sections.append("【目标状态来源与版本】\n" + _json(state_meta))
    if evaluation_details:
        sections.append("【逐题结果（部分指标可能不提供）】\n" + _json(evaluation_details))
    if check_feedback:
        sections.append(
            "【补查任务执行反馈】上一轮补查任务在本轮计划/执行中的实际情况（planned=已安排步骤、"
            "attempted=实际尝试、evidence_gained=拿到证据）。是否满足补查目标（expected_evidence）"
            "需你依据实际证据判断；单项补查完成不等于归因证据充分，不得把仅计划/失败/跳过当作完成：\n"
            + _json(check_feedback)
        )
    if unavailable:
        sections.append("【不可获得信息】\n" + _json(unavailable))
    if history:
        history_text = _json(history)
        if any(item.get("checks") for item in history):
            history_text += (
                "\n\n上一轮提出的补查项必须在本轮计划中被实际执行（使用同类工具）；"
                "若本轮没有沿着补查方向取证，运行会被判定为「补查跑偏」而停止。"
            )
        sections.append("【诊断历史】\n" + history_text)
    output_requirement = "【输出要求】只返回一个 AttributionOutput JSON 对象，字段如下：\n" + _json(
        ATTRIBUTION_SCHEMA_GUIDE
    )
    if authorized_targets:
        authorized_view = [
            {"proposal_type": kind, "target_component": component}
            for kind, component in authorized_targets
        ]
        output_requirement += (
            "\n\n【已授权变更目标】提案只能命中下列 (proposal_type, target_component) 组合，"
            "target_component 必须**逐字原样**取自本清单，不得自行改写、追加说明或另造名称；"
            "若没有与根因匹配的已授权目标，则 change_proposals 输出空数组，不要编造目标：\n"
            + _json(authorized_view)
        )
        # 只为已授权的 proposal_type 展示对应的 change_content 字段契约：
        # 未授权的类型本就不该产出，展示其契约反而会诱导模型越权提案。
        contracts = {
            kind: CHANGE_CONTENT_CONTRACT[kind]
            for kind, _ in authorized_targets
            if kind in CHANGE_CONTENT_CONTRACT
        }
        if contracts:
            output_requirement += (
                "\n\n【change_content 字段契约】不同 proposal_type 的 change_content.before/after"
                " 必须严格按下列结构填写（执行器按此契约校验，字段缺失或结构不符会导致提案生效失败）：\n"
                + _json(contracts)
            )
    if attribution_skeleton:
        output_requirement += (
            "\n\n【固定字段】attribution 中的以下字段由系统给定，必须原样保留，不要改写：\n"
            + _json(attribution_skeleton)
        )
    sections.append(output_requirement)
    return "\n\n".join(sections)


__all__ = [
    "ATTRIBUTION_SCHEMA_GUIDE",
    "ATTRIBUTION_SYSTEM_PROMPT",
    "CHANGE_CONTENT_CONTRACT",
    "ROOT_CAUSE_GUIDE",
    "SUFFICIENCY_GUIDE",
    "VALUE_SEMANTICS_NOTE",
    "build_attribution_user_prompt",
    "evidence_view",
    "incident_view",
    "metric_window_view",
    "step_view",
]
