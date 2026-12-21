"""risk_policy 风险分级：红队库入库判 HIGH（双签）与中/低风险单签。"""

from __future__ import annotations

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    ProposalType,
    RiskLevel,
)
from openkb_eval.evolve.risk_policy import (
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
