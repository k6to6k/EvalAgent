"""归因 LLM 调用失败 → 模板规则归因回退（REQ-F-07 / REQUIREMENTS L319）。

复现依据：修复前 ``AttributionStage.run`` 在 ``LLMCallFailed`` 分支直接返回
``FAILED + ABORTED``，违反权威文档 L319「LLM 调用失败 → 回退到模板规则归因」。
本测试断言回退产物：不 ABORTED、给候选根因、status 恒为 INSUFFICIENT_EVIDENCE /
UNRESOLVED、不生成提案。
"""

from __future__ import annotations

from typing import Any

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
from openkb_eval.evolve.llm.base import LLMRequest
from openkb_eval.evolve.llm.openai_compat import LLMCallFailed
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage


class _FailingClient:
    """注入 LLMCallFailed 的客户端（模拟模型服务网络异常）。"""

    model_name = "failing-llm"

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> Any:
        budget.consume_llm_call()
        raise LLMCallFailed(
            "模型服务网络异常: ConnectError",
            error_code="LLM_CALL_NETWORK_ERROR",
            detail={"phase": "network", "error_type": "ConnectError"},
        )


def _incident(run_id: str = "RUN-ATTR-FB") -> Incident:
    return Incident(
        incident_id=f"INC-{run_id}",
        target_id="SYS-MOCK-001",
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
        summary="两周下降 21pp",
        status=IncidentStatus.OPEN,
    )


def _ev(eid: str, source: EvidenceSource, summary: str) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid,
        source=source,
        locator=f"mock://{source.value.lower()}/{eid}",
        supports="",
        produced_by_step=1,
        summary=summary,
    )


def _step(step_id: int, tool: str, evidence: list[str]) -> StepResult:
    return StepResult(step_id=step_id, tool=tool, status=StepStatus.OK,
                      evidence_refs=evidence, is_mock=True)


def _run(report: ActionReport) -> tuple[Any, RunContext]:
    ctx = RunContext(
        run_id="RUN-ATTR-FB",
        target_id="SYS-MOCK-001",
        trigger_level="T2",  # type: ignore[arg-type]
        trigger_source="pytest",
        trigger_time=utcnow(),
        budget=BudgetLedger(),
    )
    ctx.incident = _incident()
    ctx.action_report = report
    stage = AttributionStage(_FailingClient(), AttributionInput(change_log_summary="pytest"))
    return stage.run(ctx), ctx


def test_llm_call_failed_falls_back_to_template_rule_with_candidate() -> None:
    """命中 RETRIEVAL 关键词 → 回退归因给出候选根因，不 ABORTED、不生成提案。"""
    report = ActionReport(
        recipe_id="RCP-1",
        steps=[_step(1, "probe.retrieve", ["EV-01"])],
        evidence=[_ev("EV-01", EvidenceSource.PROBE_RAW, "检索命中比例下降")],
    )
    outcome, ctx = _run(report)

    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    assert outcome.terminal_state is None  # 终态由主控裁决，不是直接 ABORTED
    assert outcome.signals_replan is True
    assert outcome.extra["template_rule_fallback"] is True

    out = ctx.attribution_output
    assert out is not None
    assert out.attribution.status is AttributionStatus.INSUFFICIENT_EVIDENCE
    assert out.attribution.root_cause_class.value == "RETRIEVAL"
    assert out.attribution.confidence_note == "template_rule_fallback"
    assert out.attribution.needs_further_probe is True
    assert len(out.change_proposals) == 0  # 回退不生成提案
    assert len(out.attribution.evidence_chain) == 1
    assert out.attribution.evidence_chain[0].evidence_id == "EV-01"


def test_llm_call_failed_falls_back_to_unresolved_without_hit() -> None:
    """证据不命中任何根因关键词 → 回退归因为 UNRESOLVED，不伪造根因。"""
    report = ActionReport(
        recipe_id="RCP-1",
        steps=[_step(1, "probe.query", ["EV-01"])],
        evidence=[_ev("EV-01", EvidenceSource.PROBE_RAW, "无关键词的普通观测")],
    )
    outcome, ctx = _run(report)

    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    out = ctx.attribution_output
    assert out is not None
    assert out.attribution.status is AttributionStatus.UNRESOLVED
    assert out.attribution.root_cause_class is None
    assert out.attribution.confidence_note == "template_rule_fallback"
    assert len(out.change_proposals) == 0
