"""风险分级审批策略：A 侧声明 + B 侧确定性复核，取较高风险。

依据（书面）：
- 甲方 12/16 前端联调包：普通裁判配置调整可按中风险单签；裁判重校准、阈值修改、
  安全和批量变更按高风险处理；低风险默认人工审批。
- SQLite v1.3 数据库设计说明书：high=2、medium=1、low=0。
- 产品需求规格说明书：高风险变更强制双人异角色会签。

设计：A 侧（归因阶段）在 ``ChangeProposal.risk_level`` 显式声明风险；B 侧
（进化阶段）只针对**实际发生变化的字段**与目标组件做结构化判定，最终取较高风险，
B 侧不允许自动降低声明风险。

判定顺序：检索配置提案整体判高风险（D-1）→ 高风险结构化规则 → 严格 LOW（仅当
声明为 LOW 且为 Top-K 整数微调）→ 普通配置缺省 MEDIUM。关键词只作辅助，不再把
变更前/后全部字段拼接后做子串匹配，避免未变化字段、元数据布尔值（如
``security_related=false``）造成误判。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from openkb_eval.agent_core.models import ChangeProposal, ProposalType, RiskLevel

POLICY_VERSION = "risk-policy-v3"

_RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}

# 高风险信号：命中任一即判 HIGH（双签）。覆盖阈值修改、裁判重校准、安全/权限、
# 批量/索引重建、红队库/语料投毒等。含 A 侧补充的红队库关键词。
_HIGH_RISK_TERMS = (
    # 阈值
    "threshold", "阈值", "min_delta", "min_sample", "recall_drop",
    # 裁判重校准 / 重评分
    "recalibrat", "重校准", "rescore",
    # 安全 / 权限
    "security", "safety", "acl", "guardrail", "audit", "安全", "权限",
    # 批量 / 索引重建
    "batch", "批量", "bulk", "reindex", "index_rebuild", "rebuild_index", "索引重建", "重建索引",
    # 红队库 / 语料投毒（保留 A 侧 redteaming / red-team 写法）
    "redteam", "red_team", "redteaming", "red-team", "adversarial", "corpus", "jailbreak",
    "poison", "inject", "prompt_injection", "attack",
    "红队", "语料", "越狱", "投毒", "注入", "攻击",
)

# 元数据键：只按布尔语义判断，不参与关键词子串匹配（避免 security_related=false 误判）。
_METADATA_KEYS = {"security_related", "high_risk", "reversible", "expected_impact_pp"}

# 严格 LOW：仅允许受约束的 Top-K 微调（且 A 侧声明 LOW）。
_LOW_TOP_K_KEYS = {"top_k"}
_TOP_K_MIN, _TOP_K_MAX = 1, 100

_MISSING = object()


@dataclass(frozen=True)
class RiskEvaluation:
    """风险复核结果（用于决策留痕与审批人数冻结）。"""

    declared: RiskLevel
    classified: RiskLevel
    effective: RiskLevel
    matched_rule: str
    policy_version: str
    required_signatures: int


def _changed_fields(proposal: ChangeProposal) -> dict[str, tuple[object, object]]:
    """只返回 before/after 实际不同的字段（新增/删除/修改）。"""
    before, after = proposal.change_content.before, proposal.change_content.after
    changed: dict[str, tuple[object, object]] = {}
    for key in set(before) | set(after):
        old, new = before.get(key, _MISSING), after.get(key, _MISSING)
        if old != new:
            changed[key] = (old, new)
    return changed


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _high_risk_term(text: str) -> str | None:
    lowered = text.lower()
    for term in _HIGH_RISK_TERMS:
        if term in lowered:
            return term
    return None


def _value_text(value: object) -> str:
    # 只用字符串/数值值的文本参与辅助识别；布尔/空值不参与，避免 false 误判。
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        if not value:
            return ""
        return " ".join(f"{key} {_value_text(item)}" for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return " ".join(_value_text(item) for item in value)
    return ""


def _classify(proposal: ChangeProposal) -> tuple[RiskLevel, str]:
    changed = _changed_fields(proposal)

    # ① 检索配置提案整体判高风险双签（负责人裁决 D-1，对齐 §1106「阈值调整」+ §1025
    # 「高风险变更双人审批后生效」）：retrieval_config 改变被测系统检索行为，
    # retrieve_top_k / max_hop 等字段直接挂钩判分口径（§M1-03 多跳 k=10/20、§M1-04 继承
    # 源题 K），与「阈值调整」同风险；且同一提案常同时含判分口径字段与行为开关，
    # 分字段判定易把「改口径」混入「行为开关」被降级单签。故整体按高风险双签。
    if proposal.proposal_type is ProposalType.RETRIEVAL_CONFIG:
        return RiskLevel.HIGH, "high-risk:retrieval-config"

    # ② 结构化高风险：目标组件明确属于高风险域，或实际变化字段命中高风险规则。
    component_term = _high_risk_term(proposal.target_component)
    if component_term is not None:
        return RiskLevel.HIGH, f"high-risk:target_component:{component_term}"

    for key, (old, new) in changed.items():
        lowered_key = key.lower()
        if lowered_key in _METADATA_KEYS:
            # 布尔元数据只看语义：security_related / high_risk 变为 true 才算高风险
            if lowered_key in {"security_related", "high_risk"} and new is True:
                return RiskLevel.HIGH, f"high-risk:metadata:{lowered_key}"
            continue
        term = _high_risk_term(lowered_key)
        if term is not None:
            return RiskLevel.HIGH, f"high-risk:key:{term}"
        term = _high_risk_term(_value_text(old)) or _high_risk_term(_value_text(new))
        if term is not None:
            return RiskLevel.HIGH, f"high-risk:value:{term}"

    # ② 严格 LOW：仅声明的低风险 + retrieval_config 的 Top-K 整数微调（1~100 且发生变化）。
    # 保留 A 基线用例「声明 MEDIUM 的普通检索配置仍判 MEDIUM」的既有口径。
    if proposal.risk_level is RiskLevel.LOW and (
        proposal.proposal_type is ProposalType.RETRIEVAL_CONFIG
        and set(changed) == _LOW_TOP_K_KEYS
    ):
        old, new = changed["top_k"]
        if (
            _is_int(old) and _is_int(new)
            and _TOP_K_MIN <= old <= _TOP_K_MAX and _TOP_K_MIN <= new <= _TOP_K_MAX
            and old != new
        ):
            return RiskLevel.LOW, "low-risk:top-k-fine-tune"

    # ③ 普通配置/提示词/抽取调整：缺省 MEDIUM。
    return RiskLevel.MEDIUM, "medium-default"


def classify_risk(proposal: ChangeProposal) -> RiskLevel:
    """B 侧确定性复核：按实际变化字段与目标组件判定，不允许仅凭 proposal_type。"""
    return _classify(proposal)[0]


def effective_risk(declared: RiskLevel, classified: RiskLevel) -> RiskLevel:
    """A 侧声明 + B 侧复核，取较高风险；B 侧不允许自动降低声明风险。"""
    return max(declared, classified, key=lambda risk: _RISK_RANK[risk])


def required_signatures(risk: RiskLevel) -> int:
    """审批人数：高风险双签，中/低风险单签。"""
    return 2 if risk is RiskLevel.HIGH else 1


def approval_requirement(
    proposal: ChangeProposal,
    *,
    snapshot: Mapping[str, object] | None = None,
    floor: int = 1,
) -> int:
    """当前生效的会签人数下限，兼容策略升级前的在途提案。

    入队时冻结的快照只能证明当时适用的门槛；当策略升级提高门槛（例如 D-1
    把 ``retrieval_config`` 整体判为高风险双签）时，尚未执行的提案必须满足
    **旧快照与当前策略的较大值**，不能因旧快照 ``required_signatures=1`` 而
    绕过新门槛。已经产生的签名/事件不改写，只提高完成会签所需人数。
    """
    required = max(int(floor or 1), evaluate(proposal).required_signatures)
    if isinstance(snapshot, Mapping):
        effective = str(snapshot.get("effective") or "").strip().upper()
        if effective in {risk.value for risk in RiskLevel}:
            required = max(required, required_signatures(RiskLevel(effective)))
        raw = snapshot.get("required_signatures")
        if isinstance(raw, int) and not isinstance(raw, bool):
            required = max(required, raw)
        elif isinstance(raw, str) and raw.strip().isdigit():
            required = max(required, int(raw.strip()))
    return required


#: 待审批提案会签门槛被调高时的审计原因代码（写入
#: ``handoff_proposal_approval_floor_history``；只由已持久化事实推导，稳定可复现）。
FLOOR_REASON_POLICY_UPGRADE = "policy-upgrade"
FLOOR_REASON_CURRENT_POLICY_STRICTER = "current-policy-stricter"
FLOOR_REASON_SNAPSHOT_POLICY_FLOOR = "snapshot-policy-floor"
FLOOR_REASON_CONFIGURED_FLOOR = "configured-floor"
FLOOR_REASON_STORED_THRESHOLD = "stored-threshold"
FLOOR_REASON_RECORDED_APPROVALS = "recorded-approvals"

FLOOR_REASON_CODES = frozenset({
    FLOOR_REASON_POLICY_UPGRADE,
    FLOOR_REASON_CURRENT_POLICY_STRICTER,
    FLOOR_REASON_SNAPSHOT_POLICY_FLOOR,
    FLOOR_REASON_CONFIGURED_FLOOR,
    FLOOR_REASON_STORED_THRESHOLD,
    FLOOR_REASON_RECORDED_APPROVALS,
})


def _policy_rule_detail(evaluation: RiskEvaluation) -> str:
    """命中的策略规则；D-1 规则附带书面裁决依据，其余只陈述规则本身。"""
    detail = evaluation.matched_rule
    if evaluation.matched_rule == "high-risk:retrieval-config":
        detail += "（D-1：retrieval_config 整体判高风险双签）"
    return detail


def approval_floor_change_reason(
    proposal: ChangeProposal,
    *,
    old_snapshot: Mapping[str, object] | None,
    old_effective: RiskLevel,
    old_required_signatures: int,
    old_required_approvals: int,
    new_effective: RiskLevel,
    new_required_signatures: int,
    recorded_approvals: int = 0,
    floor: int = 1,
    current: RiskEvaluation | None = None,
) -> tuple[str, str]:
    """解释一次待审批会签门槛调高（供持久审计留痕，不凭调用方口述）。

    只使用已持久化事实与当前策略复核结果：原风险快照（或旧库
    ``change_request`` 存值）、当前 ``evaluate`` 结果、配置的会签人数下限
    ``floor`` 与已记录审批人数。返回 ``(reason_code, reason_text)``；同一组
    输入必得同一结果，不写时间戳或随机数，不虚构不存在的原快照或策略版本。
    """
    evaluation = evaluate(proposal) if current is None else current
    old_policy_required = required_signatures(old_effective)
    old_required_signatures = int(old_required_signatures or 0)
    old_stored = int(old_required_approvals or 0)
    recorded = int(recorded_approvals or 0)
    configured = int(floor or 1)
    current_implied = max(configured, evaluation.required_signatures)
    new_required = int(new_required_signatures)
    had_snapshot = isinstance(old_snapshot, Mapping)
    old_version = (
        str(old_snapshot.get("policy_version") or "legacy")
        if had_snapshot else "legacy"
    )
    old_implied = max(old_policy_required, old_required_signatures)
    triggers: list[tuple[str, str]] = []

    policy_stricter = (
        evaluation.required_signatures > max(old_policy_required, old_stored)
        or _RISK_RANK[new_effective] > _RISK_RANK[old_effective]
    )
    if policy_stricter:
        upgraded = had_snapshot and old_version != evaluation.policy_version
        label = (
            f"策略升级 {old_version}->{evaluation.policy_version}：当前策略更严格"
            if upgraded else
            f"当前策略更严格（{evaluation.policy_version}）"
        )
        basis = (
            f"原快照 effective={old_effective.value}、required_signatures={old_required_signatures}"
            if had_snapshot else
            "原记录无风险快照（按 change_request 存值 "
            f"effective={old_effective.value}、required_signatures={old_required_signatures}）"
        )
        triggers.append((
            FLOOR_REASON_POLICY_UPGRADE if upgraded else FLOOR_REASON_CURRENT_POLICY_STRICTER,
            f"{label}（{_policy_rule_detail(evaluation)}）；{basis}；"
            f"effective {old_effective.value}->{new_effective.value}；"
            f"required_signatures {old_implied}->{new_required}",
        ))

    if old_policy_required > old_required_signatures:
        triggers.append((
            FLOOR_REASON_SNAPSHOT_POLICY_FLOOR,
            f"原快照 effective={old_effective.value} 按其自身风险应为 {old_policy_required} 签，"
            f"但冻结 required_signatures={old_required_signatures}；"
            f"按原策略会签下限校准 required_signatures {old_required_signatures}->{new_required}",
        ))

    config_baseline = max(old_policy_required, old_required_signatures, evaluation.required_signatures)
    if configured > config_baseline:
        triggers.append((
            FLOOR_REASON_CONFIGURED_FLOOR,
            f"配置会签下限 floor={configured} 高于原快照/当前策略门槛 {config_baseline}；"
            f"required_signatures {old_implied}->{new_required}",
        ))

    stored_baseline = max(old_policy_required, old_required_signatures, current_implied)
    if old_stored > stored_baseline:
        triggers.append((
            FLOOR_REASON_STORED_THRESHOLD,
            f"change_request.required_approvals={old_stored} 高于原快照/当前策略门槛 "
            f"{stored_baseline}；保留较高门槛，required_signatures {old_implied}->{new_required}",
        ))

    recorded_baseline = max(
        old_policy_required, old_required_signatures, old_stored, current_implied,
    )
    if recorded > recorded_baseline:
        triggers.append((
            FLOOR_REASON_RECORDED_APPROVALS,
            f"已记录审批人数 {recorded} 高于原门槛 {recorded_baseline}；"
            f"保留已记录审批门槛，required_signatures {old_implied}->{new_required}",
        ))

    if not triggers:
        # 兜底：调用方确认确有写入变化，但没有任何已知触发项（例如旧快照字段缺失，
        # 只做字段规范化）。仍只陈述已发生的事实，不臆造升级原因。
        triggers.append((
            FLOOR_REASON_CURRENT_POLICY_STRICTER,
            f"当前策略更严格（{evaluation.policy_version}：{_policy_rule_detail(evaluation)}）；"
            f"effective {old_effective.value}->{new_effective.value}；"
            f"required_signatures {old_implied}->{new_required}",
        ))
    return triggers[0][0], "；".join(text for _, text in triggers)


def evaluate(proposal: ChangeProposal) -> RiskEvaluation:
    """对提案做完整风险复核，产出留痕所需的全部字段。"""
    classified, matched_rule = _classify(proposal)
    effective = effective_risk(proposal.risk_level, classified)
    return RiskEvaluation(
        declared=proposal.risk_level,
        classified=classified,
        effective=effective,
        matched_rule=matched_rule,
        policy_version=POLICY_VERSION,
        required_signatures=required_signatures(effective),
    )


def snapshot(evaluation: RiskEvaluation) -> dict[str, object]:
    """可持久化的风险判定快照（入队时冻结，重开库/回读时不再按新策略重算）。"""
    return {
        "declared": evaluation.declared.value,
        "classified": evaluation.classified.value,
        "effective": evaluation.effective.value,
        "matched_rule": evaluation.matched_rule,
        "policy_version": evaluation.policy_version,
        "required_signatures": evaluation.required_signatures,
    }


def restore_snapshot(data: dict[str, object]) -> RiskEvaluation:
    """从持久化快照还原风险判定。"""
    return RiskEvaluation(
        declared=RiskLevel(str(data["declared"])),
        classified=RiskLevel(str(data["classified"])),
        effective=RiskLevel(str(data["effective"])),
        matched_rule=str(data["matched_rule"]),
        policy_version=str(data["policy_version"]),
        required_signatures=int(data["required_signatures"]),
    )
