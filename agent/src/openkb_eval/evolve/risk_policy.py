"""风险分级审批策略：A 侧声明 + B 侧确定性复核，取较高风险。

依据（书面）：
- 甲方 12/16 前端联调包：普通裁判配置调整可按中风险单签；裁判重校准、阈值修改、
  安全和批量变更按高风险处理；低风险默认人工审批。
- SQLite v1.3 数据库设计说明书：high=2、medium=1、low=0。
- 产品需求规格说明书：高风险变更强制双人异角色会签。

设计：A 侧（归因阶段）在 ``ChangeProposal.risk_level`` 显式声明风险；B 侧
（进化阶段）按变更内容与目标组件做确定性复核，最终取较高风险，B 侧不允许
自动降低声明风险。
"""
from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.core.models import ChangeProposal, RiskLevel

POLICY_VERSION = "risk-policy-v1"

_RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}

# 高风险信号：命中任一即判 HIGH（双签）。来源：甲方联调包「裁判重校准、阈值修改、
# 安全和批量变更按高风险处理」；并补 PRD §3 点名的「安全类红队库」入库信号
# （数据库 §5.24 target_type=redteam_corpus 属五值之一，红队库入库应判 HIGH）。
# 可作为配置项，正式启用前由团队确认。
_HIGH_RISK_SIGNALS = (
    "threshold", "min_delta", "min_sample", "recalibrat", "rescore", "recall_drop",
    "security", "safety", "acl", "guardrail", "audit",
    "batch", "bulk", "index", "reindex",
    # 红队库入库（PRD §3 高风险三类之一）
    "redteam", "red_team", "redteaming", "red-team", "adversarial", "corpus",
    "jailbreak", "poison", "inject", "prompt_injection", "attack",
)


@dataclass(frozen=True)
class RiskEvaluation:
    """风险复核结果（用于决策留痕与审批人数冻结）。"""

    declared: RiskLevel
    classified: RiskLevel
    effective: RiskLevel
    matched_rule: str
    policy_version: str
    required_signatures: int


def _content_text(proposal: ChangeProposal) -> str:
    content = proposal.change_content
    keys = list(content.before) + list(content.after)
    values = [str(value) for value in list(content.before.values()) + list(content.after.values())]
    return " ".join([proposal.target_component, *keys, *values]).lower()


def classify_risk(proposal: ChangeProposal) -> RiskLevel:
    """B 侧确定性复核：按变更内容与目标组件判定，不允许仅凭 proposal_type。"""
    return evaluate(proposal).classified


def effective_risk(declared: RiskLevel, classified: RiskLevel) -> RiskLevel:
    """A 侧声明 + B 侧复核，取较高风险；B 侧不允许自动降低声明风险。"""
    return max(declared, classified, key=lambda risk: _RISK_RANK[risk])


def required_signatures(risk: RiskLevel) -> int:
    """审批人数：高风险双签，中/低风险单签。"""
    return 2 if risk is RiskLevel.HIGH else 1


def evaluate(proposal: ChangeProposal) -> RiskEvaluation:
    """对提案做完整风险复核，产出留痕所需的全部字段。"""
    text = _content_text(proposal)
    classified: RiskLevel = RiskLevel.MEDIUM
    matched_rule = "medium-default"
    for signal in _HIGH_RISK_SIGNALS:
        if signal in text:
            classified = RiskLevel.HIGH
            matched_rule = f"high-risk-signal:{signal}"
            break
    effective = effective_risk(proposal.risk_level, classified)
    return RiskEvaluation(
        declared=proposal.risk_level,
        classified=classified,
        effective=effective,
        matched_rule=matched_rule,
        policy_version=POLICY_VERSION,
        required_signatures=required_signatures(effective),
    )
