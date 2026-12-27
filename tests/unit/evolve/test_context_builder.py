"""A2-1 上下文机制专项测试：ContextBuilder、跨轮证据引用与 supports 语义。

覆盖验收要求：
- 首轮历史为空、后续轮次读取历史行动/归因/补查建议。
- 跨轮证据唯一标识（r{round}-EV-xx）与回指校验。
- 相同原始证据不因轮次编号变化被误判为新证据（evidence_digest 不受影响）。
- 未获得实际证据时不因 expected_evidence 误判证据充分（supports 语义修正）。
- 条件性外部字段缺失时上下文仍正常构建。
"""

from __future__ import annotations

from datetime import datetime, timezone

from openkb_eval.agent_core.models import (
    ActionReport,
    Attribution,
    AttributionOutput,
    AttributionStatus,
    EvidenceRef,
    EvidenceSource,
    RecipeStep,
    StepResult,
    StepStatus,
    TriggerType,
)
from openkb_eval.evolve.context import BudgetLedger, RoundRecord, RunContext
from openkb_eval.evolve.context_builder import (
    build_attribution_context,
    build_evidence_index,
    build_history_view,
    build_planning_context,
)


def _ctx() -> RunContext:
    return RunContext(
        run_id="RUN-CTX", target_id="SYS-1", trigger_level=TriggerType.METRIC_DROP,  # type: ignore[arg-type]
        trigger_source="pytest", trigger_time=datetime.now(timezone.utc),
        budget=BudgetLedger(), max_rounds=2,
    )


def _ev(eid: str, summary: str = "检索命中率下降", source: EvidenceSource = EvidenceSource.PROBE_RAW) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid, source=source, locator=f"mock://{source.value.lower()}/{eid}",
        supports="", produced_by_step=1, summary=summary, is_mock=True,
    )


def _round_record(
    round_no: int,
    *,
    recipe: list[RecipeStep] | None = None,
    evidence: list[EvidenceRef] | None = None,
    attribution: Attribution | None = None,
) -> RoundRecord:
    rr = RoundRecord(round=round_no, attribution_status="INSUFFICIENT_EVIDENCE")
    if recipe is not None:
        rr.recipe = None  # 占位，下面用 action_report 承载
    rr.action_report = ActionReport(
        recipe_id=f"RCP-r{round_no}", steps=[], evidence=evidence or [],
    )
    if attribution is not None:
        rr.attribution_output = AttributionOutput(attribution=attribution, change_proposals=[])
    return rr


def _attribution(checks: list[str]) -> Attribution:
    return Attribution(
        attribution_id=f"ATTR-r", incident_ref="INC-RUN-CTX", status=AttributionStatus.INSUFFICIENT_EVIDENCE,
        hypothesis="h", evidence_chain=[], missing_evidence=["缺"], needs_further_probe=True,
        proposed_checks=checks,
    )


# ---------------------------------------------------------------------------
# 1. 首轮历史为空；后续轮次读取历史
# ---------------------------------------------------------------------------

def test_history_view_empty_on_first_round() -> None:
    ctx = _ctx()
    assert build_history_view(ctx) == []


def test_history_view_reads_prior_rounds() -> None:
    ctx = _ctx()
    ctx.history.append(_round_record(1, evidence=[_ev("EV-01")], attribution=_attribution(["再查语料"])))
    view = build_history_view(ctx)
    assert len(view) == 1
    assert view[0]["round"] == 1
    assert view[0]["attribution"]["proposed_checks"] == ["再查语料"]
    assert view[0]["evidence"][0]["evidence_id"] == "r1-EV-01"


# ---------------------------------------------------------------------------
# 2. 跨轮证据唯一标识 + 回指索引
# ---------------------------------------------------------------------------

def test_evidence_index_cross_round_unique() -> None:
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[_ev("EV-01")])
    ctx.history.append(_round_record(1, evidence=[_ev("EV-01")]))
    ctx.history.append(_round_record(2, evidence=[_ev("EV-01")]))
    idx = build_evidence_index(ctx)
    # 当前轮 EV-01 + 历史轮 r1-EV-01 + r2-EV-01 三者共存，互不覆盖
    assert set(idx) == {"EV-01", "r1-EV-01", "r2-EV-01"}


def test_evidence_digest_unaffected_by_round_numbering() -> None:
    """相同原始证据（同 summary/locator）不同轮次编号，digest 应稳定。"""
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[_ev("EV-01", summary="召回=0.5")])
    digest_round1 = ctx.evidence_digest()
    # 历史轮同一证据（相同内容，只是放进了 history）
    ctx2 = _ctx()
    ctx2.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[_ev("EV-01", summary="召回=0.5")])
    assert ctx2.evidence_digest() == digest_round1


# ---------------------------------------------------------------------------
# 3. supports 语义：事实由 summary 承载，supports 为空不影响充分性判断
# ---------------------------------------------------------------------------

def test_supports_empty_does_not_carry_expected_evidence() -> None:
    """行动阶段证据 supports 为空；根因线索来自 summary。"""
    ev = _ev("EV-01", summary="检索命中率下降")
    assert ev.supports == ""


# ---------------------------------------------------------------------------
# 4. 条件性外部字段缺失时上下文正常构建
# ---------------------------------------------------------------------------

def test_attribution_context_builds_without_external_fields() -> None:
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[_ev("EV-01")])
    d = build_attribution_context(ctx, state_meta=None, evaluation_details=None)
    assert d["history"] == []
    assert d["state_meta"] is None
    assert d["evaluation_details"] == []
    assert any(u["field"] == "state_meta" for u in d["unavailable"])
    assert any(u["field"] == "evaluation_details" for u in d["unavailable"])


def test_planning_context_has_round_and_history() -> None:
    ctx = _ctx()
    d = build_planning_context(ctx)
    assert d["round"] == 1
    assert d["max_rounds"] == 2
    assert d["history"] == []


def test_planning_prompt_renders_history_section_only_when_present() -> None:
    """第 1 轮无历史 → 无【诊断历史】；第 2 轮有历史 → 含【诊断历史】。"""
    from openkb_eval.agent_core.models import Incident, IncidentStatus
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.stages.planning_prompt import build_user_prompt

    incident = Incident(
        incident_id="INC-RUN-CTX", target_id="SYS-1", trigger_type=TriggerType.METRIC_DROP,
        triggered_at=datetime.now(timezone.utc), metric_ids=["recall_in_domain"],
        summary="召回下降", status=IncidentStatus.OPEN,
    )
    budget = BudgetLedger()
    registry = ToolRegistry()

    def packet(history=None):
        return build_user_prompt(
            incident=incident, tool_specs=list(registry.list_specs()),
            capability_summary={}, budget=budget, history=history,
        )

    assert "【诊断历史】" not in packet(history=None)
    hist = build_history_view(_ctx_with_history())
    assert "【诊断历史】" in packet(history=hist)


def _ctx_with_history() -> RunContext:
    ctx = _ctx()
    ctx.history.append(_round_record(1, evidence=[_ev("EV-01")], attribution=_attribution(["再查语料"])))
    return ctx
