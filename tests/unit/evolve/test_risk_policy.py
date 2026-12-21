"""risk_policy 风险分级：红队库入库判 HIGH（双签）与中/低风险单签。"""

from __future__ import annotations

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve.risk_policy import (
    FLOOR_REASON_CONFIGURED_FLOOR,
    FLOOR_REASON_CURRENT_POLICY_STRICTER,
    FLOOR_REASON_POLICY_UPGRADE,
    FLOOR_REASON_STORED_THRESHOLD,
    approval_floor_change_reason,
    approval_requirement,
    classify_risk,
    effective_risk,
    evaluate,
    required_signatures,
)


def _proposal(
    target_component: str,
    change_before: dict,
    change_after: dict,
    *,
    declared: RiskLevel = RiskLevel.MEDIUM,
    proposal_type: ProposalType = ProposalType.TARGET_DATA,
) -> ChangeProposal:
    return ChangeProposal(
        proposal_id="CP-RISK",
        incident_ref="INC-1",
        attribution_ref="ATTR-1",
        proposal_type=proposal_type,
        target_component=target_component,
        change_content=ChangeContent(before=change_before, after=change_after),
        rationale="风险分级复测",
        evidence_chain=["EV-1"],
        expected_gain="+5pp",
        rollback_plan="回滚至上一版本",
        risk_level=declared,
    )


def test_redteam_corpus_signals_classify_as_high() -> None:
    """红队库入库相关信号命中任一即判 HIGH（甲方 PRD §3 高风险三类之一）。"""
    for component, after in [
        ("redteam_corpus", {"新增攻击载荷": "jailbreak 变体"}),
        ("data", {"red_team": "注入 47 条对抗样本"}),
        ("data", {"adversarial": "对抗样本入库"}),
        ("data", {"poison": "投毒样本入库"}),
        ("data", {"prompt_injection": "提示注入载荷"}),
    ]:
        proposal = _proposal(component, {"before": "x"}, after)
        evaluation = evaluate(proposal)
        assert evaluation.classified is RiskLevel.HIGH, (component, after)
        assert evaluation.required_signatures == 2, (component, after)


def test_retrieval_config_change_is_high_with_two_signatures() -> None:
    """D-1 裁决：retrieval_config 整体按高风险双签（§1106 阈值调整 + §1025）。

    retrieval_config 的 retrieve_top_k / max_hop 直接挂钩判分口径（§M1-03 多跳
    k=10/20、§M1-04 继承源题 K），与「阈值调整」同风险；同一提案常同时含判分口径
    字段与行为开关，故整体判 HIGH，required_signatures=2。
    """
    proposal = _proposal(
        "retrieval", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
    )
    evaluation = evaluate(proposal)
    assert evaluation.classified is RiskLevel.HIGH
    assert evaluation.matched_rule == "high-risk:retrieval-config"
    assert evaluation.required_signatures == 2


def test_plain_config_change_stays_medium() -> None:
    """非检索配置的普通配置调整（无高风险信号）仍保持中风险单签。"""
    proposal = _proposal(
        "extraction", {"top_k": 5}, {"top_k": 8}, proposal_type=ProposalType.EXTRACTION_CONFIG,
    )
    evaluation = evaluate(proposal)
    assert evaluation.classified is RiskLevel.MEDIUM
    assert evaluation.required_signatures == 1


def test_effective_risk_takes_the_higher() -> None:
    """A 侧声明 + B 侧复核取较高风险，B 侧不允许自动降级。"""
    # 声明 LOW，但内容命中高风险信号 → effective 为 HIGH。
    proposal = _proposal("data", {"before": "x"}, {"jailbreak": "载荷"}, declared=RiskLevel.LOW)
    evaluation = evaluate(proposal)
    assert evaluation.declared is RiskLevel.LOW
    assert evaluation.effective is RiskLevel.HIGH

    # 声明 HIGH，内容无信号 → effective 仍 HIGH（不降级）。
    high = _proposal("retrieval", {"top_k": 5}, {"top_k": 8}, declared=RiskLevel.HIGH)
    assert effective_risk(high.risk_level, classify_risk(high)) is RiskLevel.HIGH


def test_required_signatures_by_risk() -> None:
    assert required_signatures(RiskLevel.HIGH) == 2
    assert required_signatures(RiskLevel.MEDIUM) == 1
    assert required_signatures(RiskLevel.LOW) == 1


_LEGACY_V2_SNAPSHOT = {
    "declared": "MEDIUM",
    "classified": "MEDIUM",
    "effective": "MEDIUM",
    "matched_rule": "medium-default",
    "policy_version": "risk-policy-v2",
    "required_signatures": 1,
}


def test_approval_requirement_takes_max_of_frozen_snapshot_current_policy_and_floor() -> None:
    """策略升级后的待审批单取旧快照、当前策略与配置下限的较大值，不降级。"""
    retrieval = _proposal(
        "retrieval", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
    )
    # 旧 v2 快照 MEDIUM/1，但当前 v3 对 retrieval_config 要求双签 -> 2。
    assert approval_requirement(retrieval, snapshot=_LEGACY_V2_SNAPSHOT, floor=1) == 2
    # 无快照历史单不能按当前策略单签放行。
    assert approval_requirement(retrieval, snapshot=None, floor=1) == 2
    # 配置下限更高时取配置下限；旧快照写字符串门槛也按数字口径取值。
    assert approval_requirement(retrieval, snapshot=_LEGACY_V2_SNAPSHOT, floor=3) == 3
    assert approval_requirement(
        retrieval, snapshot={"effective": "MEDIUM", "required_signatures": "4"}, floor=1,
    ) == 4
    # 普通中风险变更仍单签；若旧快照已要求 2 人，则保留旧快照门槛。
    extraction = _proposal(
        "extraction", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.EXTRACTION_CONFIG,
    )
    assert approval_requirement(extraction, snapshot=None, floor=1) == 1
    assert approval_requirement(
        extraction, snapshot={**_LEGACY_V2_SNAPSHOT, "required_signatures": 2}, floor=1,
    ) == 2


def test_floor_change_reason_for_legacy_snapshot_is_stable_policy_upgrade() -> None:
    """旧 v2 快照被 v3 抬高门槛：原因只由持久化事实推导，重复调用结果一致。"""
    proposal = _proposal(
        "retrieval", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
        declared=RiskLevel.MEDIUM,
    )
    current = evaluate(proposal)
    kwargs = dict(
        old_snapshot=_LEGACY_V2_SNAPSHOT,
        old_effective=RiskLevel.MEDIUM,
        old_required_signatures=1,
        old_required_approvals=1,
        new_effective=RiskLevel.HIGH,
        new_required_signatures=2,
        current=current,
    )
    first = approval_floor_change_reason(proposal, **kwargs)
    second = approval_floor_change_reason(proposal, **kwargs)
    assert first == second
    code, text = first
    assert code == FLOOR_REASON_POLICY_UPGRADE
    assert "risk-policy-v2->risk-policy-v3" in text
    assert "D-1" in text and "retrieval_config 整体判高风险双签" in text
    assert "原快照 effective=MEDIUM、required_signatures=1" in text
    assert "effective MEDIUM->HIGH" in text
    assert "required_signatures 1->2" in text


def test_floor_change_reason_without_snapshot_does_not_invent_one() -> None:
    """无快照历史单不得伪造原快照/策略版本，原因陈述可核实的库内存值。"""
    proposal = _proposal(
        "retrieval", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
    )
    code, text = approval_floor_change_reason(
        proposal,
        old_snapshot=None,
        old_effective=RiskLevel.MEDIUM,
        old_required_signatures=1,
        old_required_approvals=1,
        new_effective=RiskLevel.HIGH,
        new_required_signatures=2,
        current=evaluate(proposal),
    )
    assert code == FLOOR_REASON_CURRENT_POLICY_STRICTER
    assert "原记录无风险快照" in text and "change_request 存值" in text
    assert "risk-policy-v2" not in text
    assert "D-1" in text
    assert "effective MEDIUM->HIGH" in text
    assert "required_signatures 1->2" in text


def test_floor_change_reason_for_configured_floor_and_stored_threshold() -> None:
    """配置下限或库内既有门槛高于策略时，原因指出真实来源而不是笼统称策略升级。"""
    extraction = _proposal(
        "extraction", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.EXTRACTION_CONFIG,
    )
    current = evaluate(extraction)
    assert current.effective is RiskLevel.MEDIUM and current.required_signatures == 1
    snapshot = {
        "declared": "MEDIUM",
        "classified": "MEDIUM",
        "effective": "MEDIUM",
        "matched_rule": "medium-default",
        "policy_version": "risk-policy-v3",
        "required_signatures": 1,
    }
    code, text = approval_floor_change_reason(
        extraction,
        old_snapshot=snapshot,
        old_effective=RiskLevel.MEDIUM,
        old_required_signatures=1,
        old_required_approvals=2,
        new_effective=RiskLevel.MEDIUM,
        new_required_signatures=2,
        floor=2,
        current=current,
    )
    assert code == FLOOR_REASON_CONFIGURED_FLOOR
    assert "floor=2" in text and "required_signatures 1->2" in text
    assert "策略升级" not in text

    retrieval = _proposal(
        "retrieval", {"top_k": 5}, {"top_k": 8},
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
    )
    high_snapshot = {
        "declared": "HIGH",
        "classified": "HIGH",
        "effective": "HIGH",
        "matched_rule": "high-risk:retrieval-config",
        "policy_version": "risk-policy-v3",
        "required_signatures": 2,
    }
    code, text = approval_floor_change_reason(
        retrieval,
        old_snapshot=high_snapshot,
        old_effective=RiskLevel.HIGH,
        old_required_signatures=2,
        old_required_approvals=3,
        new_effective=RiskLevel.HIGH,
        new_required_signatures=3,
        floor=1,
        current=evaluate(retrieval),
    )
    assert code == FLOOR_REASON_STORED_THRESHOLD
    assert "required_approvals=3" in text and "required_signatures 2->3" in text
    assert "策略升级" not in text
