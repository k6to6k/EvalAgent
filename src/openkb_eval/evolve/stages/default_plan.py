"""A1 确定性默认取证策略（11-P01）。

LLM 规划连续校验失败、修订重试预算耗尽或模型调用预算耗尽时，由**确定性代码**
生成最小的只读取证计划（不调用 LLM），交给既有 ``PlanValidator`` 校验后进入行动阶段。

业务依据（合同第一条第 3 款(3) / 甲方中期验收 11-P01 / 1225 A 侧对接）：
- 结构化输出校验失败、重试不超过 2 次、确定性默认动作；
- 不能把直接返回 PLAN_FAILED 当作默认动作。

策略（按异常指标类别映射只读取证方向，取最小有效计划）：
| 异常类别 | 候选取证方向 | 本实现落点 |
| RETRIEVE    | 检查真实失败样本/索引信息 | probe.audit（corpus_stats + embedding_version） |
| EXTRACTION  | 检查语料/源文             | probe.audit（corpus_stats） |
| CONFIG_PROMPT（拒答/答案质量） | 检查语料与索引 | probe.audit（corpus_stats + embedding_version） |
| ASSET       | 检查文档/集合/向量版本   | probe.audit（corpus_stats + embedding_version） |
| SECURITY    | 只读观测，**不主动注入** | probe.audit（acl_model） |

边界：
- 不生成 Inject/Rollback、不生成写操作（只读 audit）；
- 参数只来自真实 Incident 指标编码与工具契约（audit scopes 枚举），不编造失败题目；
- 默认计划必须经 ``PlanValidator`` 校验，**不设校验豁免**；
- 无可用只读工具 / 规则无命中 → 返回 ``None`` + 原因（上游据此 PLAN_FAILED）。
"""
from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.agent_core.models import (
    DatasetRef,
    EvalRecipe,
    Incident,
    RecipeStep,
    SamplingIntent,
    ToolSideEffect,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.metric_ids import describe, to_code

#: A1-F2 稳定事件编码 + 固定脱敏说明（进 runlog 白名单投影）。
EVENT_TOOL_UNAVAILABLE = ("DEFAULT_PLAN_TOOL_UNAVAILABLE", "默认取证工具不可用（未注册/未实现占位/非只读）")
EVENT_PROBE_INPUT_MISSING = ("DEFAULT_PLAN_PROBE_INPUT_MISSING", "缺少合法 query/question 输入，query/retrieve 默认动作不可用")
EVENT_DATASET_CONFLICT = ("DEFAULT_PLAN_DATASET_CONFLICT", "数据集版本与 Incident 不一致，未绑定该数据集")
EVENT_DATASET_INCIDENT_CONFLICT = ("DEFAULT_PLAN_DATASET_INCIDENT_CONFLICT", "Incident 中同一数据集存在多个不一致版本，未绑定")
EVENT_DATASET_MISSING = ("DEFAULT_PLAN_DATASET_MISSING", "数据集不在目录快照中，未绑定")
EVENT_DATASET_UNCONFIRMED = ("DEFAULT_PLAN_DATASET_UNCONFIRMED", "数据集缺少 Incident 版本确认，未绑定")

#: 非确切版本 token（与 latest/* 互补，排除 UNVERIFIED 等未核实哨兵）。
_UNAVAILABLE_VERSION_TOKENS = frozenset({
    "", "latest", "*", "unverified", "unavailable", "engineering", "none",
})


def _is_exact_version(ver: str) -> bool:
    """确切版本才可绑定：排除空/latest/*/unverified/unavailable/engineering/none。"""
    return ver.strip().casefold() not in _UNAVAILABLE_VERSION_TOKENS


def _parse_version_token(raw: str) -> tuple[str, str] | None:
    """解析单个 ``dataset_id@version``；非确切版本返回 ``None``。"""
    ds_id, sep, ver = str(raw).partition("@")
    if sep and _is_exact_version(ver):
        return ds_id.strip(), ver.strip()
    return None

#: 指标类别 → audit scopes（与 mock_tools.AUDIT_SPEC 的 scopes 枚举一致）。
#: 只映射**只读**观测 scope，不含注入/写操作。
_SCOPES_BY_CATEGORY: dict[str, tuple[str, ...]] = {
    "retrieval": ("corpus_stats", "embedding_version"),
    "extraction": ("corpus_stats",),
    "answer": ("corpus_stats", "embedding_version"),
    "asset": ("corpus_stats", "embedding_version"),
    "security": ("acl_model",),
}

#: 类别 → 人类可读的中文说明（写进 StepOutcome 的 purpose）。
_CATEGORY_LABEL: dict[str, str] = {
    "retrieval": "检索召回/排序",
    "extraction": "抽取质量/幻觉",
    "answer": "拒答/答案质量",
    "asset": "资产质量",
    "security": "安全指标",
}

_SECURITY_PREFIXES = ("acl_", "injection_", "poison_", "pii_", "jailbreak_", "mia_")
_ASSET_CODES = frozenset({"stale_doc_rate", "embedding_consistency"})
_ANSWER_CODES = frozenset({"faithfulness", "citation_coverage"})


def classify_metric(metric_id: str) -> str | None:
    """按异常指标编码判定类别；无法判定返回 ``None``。"""
    code = to_code(metric_id)
    if code.startswith("recall_") or code == "ndcg":
        return "retrieval"
    if code.startswith("extraction_") or code.startswith("relation_") or code.startswith("entity_"):
        return "extraction"
    if code.startswith("refusal_") or code.startswith("false_refusal_") or code.startswith("answer_"):
        return "answer"
    if code in _ANSWER_CODES:
        return "answer"
    if code in _ASSET_CODES:
        return "asset"
    if code.startswith(_SECURITY_PREFIXES):
        return "security"
    return None


@dataclass(frozen=True)
class DefaultPlanOutcome:
    """默认计划构建结果。``object`` 为 None 时 ``reason`` 说明为什么不可用。"""

    recipe: EvalRecipe | None
    reason: str = ""
    #: 候选动作选择 / 不可用原因（进运行日志，便于追溯默认策略为何这么选）。
    notes: tuple[str, ...] = ()
    #: A1-F2：稳定事件编码 + 固定脱敏说明（code, message），供 planning 用 add_note 持久化。
    events: tuple[tuple[str, str], ...] = ()


def _tool_availability(registry: ToolRegistry, name: str) -> tuple[bool, str]:
    """默认动作可用性：已注册 + 非未实现占位 + 只读。

    区分三类：未注册 / 未实现占位（``UnimplementedTool``，有 ``unimplemented_reason``，
    调用返回 1004 NOT_SUPPORTED）/ 真实可用（已实现）。占位工具**不当**默认动作。
    """
    if not registry.has(name):
        return False, f"{name} 未注册"
    tool = registry.get(name)
    if getattr(tool, "unimplemented_reason", ""):
        return False, f"{name} 为未实现占位工具（{getattr(tool, 'unimplemented_reason', '')}）"
    if tool.spec.side_effects is not ToolSideEffect.READ_ONLY:
        return False, f"{name} 非只读（side_effects={tool.spec.side_effects.value}）"
    return True, ""


def _has_failure_question(incident: Incident) -> bool:
    """Incident 是否携带合法的失败题目（query/question 输入来源）。

    当前 ``Incident`` 只有指标编码/窗口/摘要，无 question/query 字段；
    不编造输入、不绕过数据访问权限 → 返回 False。
    """
    for attr in ("question", "query", "failed_question"):
        value = getattr(incident, attr, None)
        if isinstance(value, str) and value.strip():
            return True
    return False


def _incident_dataset_versions(
    incident: Incident, metric_ids: list[str],
) -> tuple[dict[str, str], set[str]]:
    """从 Incident 取异常指标对应的 dataset_id → 确切 version（A1 版本一致性）。

    返回 ``(versions, conflicts)``：``conflicts`` 是同一 dataset_id 出现**多个不一致
    确切版本**的集合——不静默覆盖，由调用方据此不绑定并记录冲突。
    只保留确切版本（排除空/latest/*/unverified/unavailable/engineering/none）。
    """
    metric_codes = {to_code(m) for m in metric_ids}
    versions: dict[str, str] = {}
    conflicts: set[str] = set()

    def _record(ds_id: str, ver: str) -> None:
        if ds_id in versions:
            if versions[ds_id] != ver:
                conflicts.add(ds_id)
        else:
            versions[ds_id] = ver

    def _consume(raw: str) -> None:
        # 组合版本标签：QA-D2@v1+QA-D1@v2 —— 逐 token 解析，避免一个字符串被误当单数据集。
        for token in str(raw).split("+"):
            parsed = _parse_version_token(token)
            if parsed is not None:
                _record(*parsed)

    for entry in incident.metric_window:
        if to_code(entry.metric_id) not in metric_codes:
            continue
        _consume(entry.dataset_version or "")
    for raw in incident.dataset_versions:
        _consume(raw)
    return versions, conflicts


def build_default_recipe(
    incident: Incident, *, registry: ToolRegistry, recipe_id: str,
    catalog_snapshot: object | None = None,
) -> DefaultPlanOutcome:
    """确定性生成最小只读取证计划；不调用 LLM、不编造参数。

    :param incident: 本轮真实 Incident（可取 metric_ids）。
    :param registry: 当前运行实际装配的工具注册表（据此判断只读工具是否可用）。
    :param recipe_id: 固定标识（由调用方按 Incident 生成，避免与 LLM 计划冲突）。
    :param catalog_snapshot: 数据集目录快照（可选）；用于把默认计划的 ``dataset_refs``
        绑定到**指标适用的真实数据集确切版本**，不凭空编造。
    """
    metric_ids = [str(m) for m in (incident.metric_ids or ()) if str(m).strip()]
    if not metric_ids:
        return DefaultPlanOutcome(None, "Incident 无 metric_ids，无法按异常类别映射默认取证")

    categories: list[str] = []
    for metric_id in metric_ids:
        category = classify_metric(metric_id)
        if category is not None and category not in categories:
            categories.append(category)
    if not categories:
        return DefaultPlanOutcome(None, f"指标 {metric_ids} 无匹配的默认取证类别")

    scopes: list[str] = []
    for category in categories:
        scopes.extend(_SCOPES_BY_CATEGORY.get(category, ()))
    scopes = sorted(set(scopes))
    if not scopes:
        return DefaultPlanOutcome(None, "异常类别未映射到任何 audit scope")

    notes: list[str] = []
    events: list[tuple[str, str]] = []
    audit_usable, audit_reason = _tool_availability(registry, "probe.audit")
    if not audit_usable:
        return DefaultPlanOutcome(
            None, f"probe.audit 不可用：{audit_reason}", (audit_reason,),
            (EVENT_TOOL_UNAVAILABLE,),
        )
    # 核查 query/retrieve 合法输入来源：当前 Incident 无失败题目 → 不编造，记录限制。
    if not _has_failure_question(incident):
        notes.append("Incident 无失败题目（question/query）输入来源，query/retrieve 默认动作不可用")
        events.append(EVENT_PROBE_INPUT_MISSING)
    notes.append(f"probe.audit 可用且只读，按异常类别 {categories} 选 scopes={scopes}")

    label = "、".join(_CATEGORY_LABEL.get(c, c) for c in categories)
    # 针对性：指标适用的真实数据集（目录快照确切版本），不编造 dataset/version。
    metric_codes = sorted({to_code(m) for m in metric_ids})
    dataset_refs: list[DatasetRef] = []
    if catalog_snapshot is not None:
        # A1-F1：只有「目录确切版本 == Incident 版本」才绑定；冲突/无法确认不绑定。
        incident_versions, incident_conflicts = _incident_dataset_versions(incident, metric_ids)
        seen: set[str] = set()
        for code in metric_codes:
            alias = describe(code)
            if alias is None:
                continue
            for dataset_id in alias.datasets:
                if dataset_id in seen:
                    continue
                if dataset_id in incident_conflicts:
                    notes.append(f"数据集 {dataset_id} 在 Incident 中存在多个不一致版本，未绑定")
                    events.append(EVENT_DATASET_INCIDENT_CONFLICT)
                    continue
                item = catalog_snapshot.find(dataset_id)  # type: ignore[attr-defined]
                if item is None:
                    notes.append(f"数据集 {dataset_id} 不在目录快照中，未绑定")
                    events.append(EVENT_DATASET_MISSING)
                    continue
                incident_version = incident_versions.get(dataset_id)
                if incident_version is None:
                    notes.append(f"数据集 {dataset_id} 缺少 Incident 版本确认，未绑定")
                    events.append(EVENT_DATASET_UNCONFIRMED)
                    continue
                if item.dataset_version != incident_version:
                    notes.append(
                        f"数据集 {dataset_id} 版本冲突（目录 {item.dataset_version} != "
                        f"Incident {incident_version}），未绑定"
                    )
                    events.append(EVENT_DATASET_CONFLICT)
                    continue
                dataset_refs.append(DatasetRef(
                    dataset_id=item.dataset_id,
                    dataset_version=item.dataset_version,
                ))
                seen.add(dataset_id)
    metric_note = "、".join(metric_codes)
    step = RecipeStep(
        step_id=1,
        tool="probe.audit",
        params={"scopes": scopes},
        purpose=f"确定性默认取证：异常指标 {metric_note}（{label}）→ 审计语料/索引信息",
        expected_evidence=(
            f"audit {scopes} 返回的观测，用于解释指标 {metric_note} 的异常"
        ),
        stop_condition="取到对应 scope 的 audit 结果即停止",
    )
    recipe = EvalRecipe(
        recipe_id=recipe_id,
        incident_ref=incident.incident_id,
        intent="确定性默认取证计划（LLM 规划失败降级）",
        steps=[step],
        dataset_refs=dataset_refs,
        sampling_intent=SamplingIntent(
            sample_size=None, stratification=[], rationale="默认计划不采样（只读观测）",
        ),
        rationale=(
            f"LLM 规划连续校验失败或预算耗尽，按异常指标 {metric_note}（{label}）"
            "生成只读审计默认计划"
        ),
    )
    return DefaultPlanOutcome(
        recipe, f"按异常类别（{label}）生成只读 audit 默认计划", tuple(notes), tuple(events),
    )


__all__ = ["DefaultPlanOutcome", "build_default_recipe", "classify_metric"]
