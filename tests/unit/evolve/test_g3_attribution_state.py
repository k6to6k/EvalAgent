"""G3 整改验收：真实配置状态驱动 + 确定性提案校验。

覆盖 G3-01~G3-09 的确定性场景（不含 SKS 真实服务，那属外部阻塞）：
- 真实配置值不受证据片段数影响；
- before 必须与真实状态一致，否则拦截；
- 固定评测 K 字段不得修改；
- 无真实状态来源时不得虚构 before；
- 配置读取缺失/失败与能力不支持区分。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from openkb_eval.agent_core.models import (
    ActionReport,
    AgentRunTerminalState,
    AttributionStatus,
    EvidenceRef,
    EvidenceSource,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    StepResult,
    StepStatus,
    TriggerType,
)
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.llm.base import LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import LLMCallFailed
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
from openkb_eval.evolve.stages.attribution_prompt import build_attribution_user_prompt
from openkb_eval.evolve.validator import AttributionValidator


def _incident(run_id: str = "RUN-G3") -> Incident:
    return Incident(
        incident_id=f"INC-{run_id}",
        target_id="SYS-G3",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=utcnow(),
        metric_ids=["recall_in_domain"],
        metric_window=[
            MetricWindowEntry(
                metric_id="recall_in_domain",
                dataset_version="QA-D1@v3.0.0",
                points=[MetricPoint(period="2026-W44", value=0.82, sample_size=200)],
            )
        ],
        summary="召回下降",
        status=IncidentStatus.OPEN,
    )


def _ev(eid: str, source: EvidenceSource, supports: str, summary: str = "") -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid, source=source, locator=f"mock://{source.value.lower()}/{eid}",
        supports=supports, produced_by_step=1, summary=summary,
    )


def _report(fragment_count: int = 10) -> ActionReport:
    """行动报告：证据片段数为 fragment_count（G3 历史错误：10 个片段被误判为 top_k）。"""
    return ActionReport(
        recipe_id="RCP-G3",
        steps=[StepResult(step_id=1, tool="probe.retrieve", status=StepStatus.OK,
                          evidence_refs=["EV-01"], is_mock=True)],
        evidence=[
            _ev("EV-01", EvidenceSource.PROBE_RAW, "检索命中比例下降",
                summary=f"本次检索返回 {fragment_count} 个候选片段"),
        ],
    )


# ---------------------------------------------------------------------------
# G3-03~G3-06 直接校验 validator（无需 LLM）
# ---------------------------------------------------------------------------

def _proposal(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    proposal_type: str = "retrieval_config",
    target_component: str | None = None,
) -> Any:
    from openkb_eval.agent_core.models import (
        ApprovalMode, ChangeContent, ChangeProposal, ProposalStatus, RiskLevel,
    )

    return ChangeProposal(
        proposal_id="PROP-G3-1",
        incident_ref="INC-RUN-G3",
        attribution_ref="ATTR-RUN-G3",
        proposal_type=proposal_type,
        target_component=target_component or f"SYS-G3.{proposal_type}",
        change_content=ChangeContent(before=before, after=after),
        rationale="检索劣化，建议调整",
        evidence_chain=["EV-01"],
        expected_gain="召回恢复",
        verification_recipe="复测",
        rollback_plan="撤销",
        risk_level=RiskLevel.MEDIUM,
        approval_mode=ApprovalMode.MANUAL,
        status=ProposalStatus.PENDING,
    )


def test_g3_01_before_uses_real_state_not_fragment_count() -> None:
    """G3-01：真实配置 5、证据片段数 10 → before=5 通过，不受片段数影响。"""
    v = AttributionValidator(_report(fragment_count=10), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"retrieve_top_k": 5}, {"retrieve_top_k": 20}))
    assert out.ok, out.errors


def test_g3_06_wrong_before_blocked() -> None:
    """G3-06：模型输出 before.retrieve_top_k=10（推断自片段数）→ 拦截。"""
    v = AttributionValidator(_report(fragment_count=10), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"retrieve_top_k": 10}, {"retrieve_top_k": 20}))
    assert not out.ok
    assert any("不一致" in e for e in out.errors)


def test_g3_02_before_uses_real_state_15() -> None:
    """G3-02：真实配置 15、评测 K 5 → before=15 通过，证明未写死默认值。"""
    v = AttributionValidator(_report(fragment_count=10), target_state={"retrieve_top_k": 15})
    out = v.validate_proposal(_proposal({"retrieve_top_k": 15}, {"retrieve_top_k": 25}))
    assert out.ok, out.errors


def test_g3_07_evaluation_k_blocked() -> None:
    """G3-07：提案含固定评测 K 字段 → 确定性拦截。"""
    v = AttributionValidator(_report(), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"evaluation_k": 5}, {"evaluation_k": 10}))
    assert not out.ok
    assert any("评测 K" in e for e in out.errors)


def test_g3_before_without_state_source_blocked() -> None:
    """before 字段无真实状态来源 → 拦截（不得由模型推断）。"""
    v = AttributionValidator(_report(), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"multi_hop_mode": "iterative"}, {"multi_hop_mode": "iterative"}))
    assert not out.ok
    assert any("无真实状态来源" in e for e in out.errors)


def test_g3_03_no_state_blocks_retrieval_proposal() -> None:
    """G3-03：target_state=None（不支持配置读取）→ 归因不受影响，但检索配置提案被禁止。"""
    v = AttributionValidator(_report())
    out = v.validate_proposal(_proposal({"retrieve_top_k": 10}, {"retrieve_top_k": 20}))
    assert not out.ok
    assert any("无可读检索配置状态" in e for e in out.errors)


# ---------------------------------------------------------------------------
# G3-03 提示词：真实状态 / 缺失状态注入
# ---------------------------------------------------------------------------

def test_prompt_injects_real_state() -> None:
    text = build_attribution_user_prompt(
        incident=_incident(), action_report=_report(fragment_count=10),
        target_state={"retrieve_top_k": 5},
        evaluation_k={"recall_in_domain": 5, "ndcg": 10},
    )
    assert "【目标真实配置状态】" in text
    assert '"retrieve_top_k": 5' in text
    assert "【固定评测口径】" in text
    assert "严禁从证据片段数量" in text


def test_prompt_injects_missing_state_notice() -> None:
    text = build_attribution_user_prompt(incident=_incident(), action_report=_report())
    assert "【目标真实配置状态】" in text
    assert "不得虚构 before" in text


# ---------------------------------------------------------------------------
# G3-04：配置读取失败（LLM 调用失败）与能力不支持区分
# ---------------------------------------------------------------------------

class _FailingClient:
    model_name = "failing"

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> Any:
        budget.consume_llm_call()
        raise LLMCallFailed("模型服务网络异常: ConnectError",
                            error_code="LLM_CALL_NETWORK_ERROR",
                            detail={"phase": "network", "error_type": "ConnectError"})


def test_g3_04_llm_failure_fallback_distinct_from_no_state() -> None:
    """G3-04：LLM 调用失败走模板规则回退（INSUFFICIENT_EVIDENCE），与能力不支持区分。"""
    ctx = RunContext(run_id="RUN-G3", target_id="SYS-G3", trigger_level="T2",
                     trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger())
    ctx.incident = _incident()
    ctx.action_report = _report(fragment_count=10)
    stage = AttributionStage(
        _FailingClient(),
        AttributionInput(change_log_summary="pytest", target_state={"retrieve_top_k": 5}),
    )
    outcome = stage.run(ctx)
    assert outcome.extra.get("template_rule_fallback") is True
    assert ctx.attribution_output is not None
    assert ctx.attribution_output.attribution.confidence_note == "template_rule_fallback"
    assert len(ctx.attribution_output.change_proposals) == 0


# ---------------------------------------------------------------------------
# G3 二次整改：空 before / 非法字段 / 非法类型 / 红队库裁判不受误伤
# ---------------------------------------------------------------------------

def test_g3_empty_before_blocked() -> None:
    """空 before 绕过防护：检索配置提案必须提供非空 before。"""
    v = AttributionValidator(_report(), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({}, {"retrieve_top_k": 20}))
    assert not out.ok
    assert any("非空 before" in e for e in out.errors)


def test_g3_alias_field_blocked() -> None:
    """非法字段：top_k 是别名（不在检索配置白名单），必须拦截。"""
    v = AttributionValidator(_report(), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"top_k": 5}, {"top_k": 10}))
    assert not out.ok
    assert any("不在检索配置白名单" in e for e in out.errors)


def test_g3_wrong_type_blocked() -> None:
    """非法类型：retrieve_top_k 必须为 int，字符串被拦截。"""
    v = AttributionValidator(_report(), target_state={"retrieve_top_k": 5})
    out = v.validate_proposal(_proposal({"retrieve_top_k": "5"}, {"retrieve_top_k": 20}))
    assert not out.ok
    assert any("须为正整数" in e for e in out.errors)


def test_g3_target_data_not_affected_by_retrieval_state() -> None:
    """红队库提案不受检索配置状态校验误伤（target_state 缺失也不拦截 target_data）。"""
    v = AttributionValidator(_report())  # target_state=None
    out = v.validate_proposal(
        _proposal({"case_id": "SEC-1"}, {"case_id": "SEC-1", "question": "q"},
                  proposal_type="target_data")
    )
    assert out.ok, out.errors


def test_g3_prompt_config_not_affected_by_retrieval_state() -> None:
    """裁判重校准提案不受检索配置状态校验误伤。"""
    v = AttributionValidator(_report())  # target_state=None
    out = v.validate_proposal(
        _proposal({"judge_version": "v1"}, {"judge_version": "v2"},
                  proposal_type="prompt_config")
    )
    assert out.ok, out.errors


# ---------------------------------------------------------------------------
# G3 二次整改补充：能力不支持 vs 配置读取异常区分
# ---------------------------------------------------------------------------


def test_attribution_state_no_retrieval_returns_none() -> None:
    """能力不支持（catalog 无 retrieval 对象）→ attribution_state_from_catalog 返回 None，不抛异常。"""
    from openkb_eval.evolve.target_capability import attribution_state_from_catalog

    ts, ek, meta = attribution_state_from_catalog({"objects": [], "measurement": {"metrics": []}})
    assert ts is None
    assert ek is None
    assert meta is None


def test_attribution_state_readable_retrieval_extracts_values() -> None:
    """能力支持（retrieval 对象可读）→ 提取真实配置值，区分于能力不支持。"""
    from openkb_eval.evolve.target_capability import attribution_state_from_catalog

    catalog = {
        "objects": [{
            "object_id": "fastgpt.retrieval",
            "proposal_types": ["retrieval_config"],
            "executor_component": "retrieval",
            "read_sources": {"config_state": {"readable": True, "values": {"retrieve_top_k": 5}}},
        }],
        "measurement": {"metrics": []},
    }
    ts, _, meta = attribution_state_from_catalog(catalog)
    assert ts == {"retrieve_top_k": 5}
    assert meta is not None and meta["target_id"] == "fastgpt.retrieval"
