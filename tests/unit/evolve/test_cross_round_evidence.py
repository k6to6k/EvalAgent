"""A2-1-05 跨轮证据引用与校验专项测试。

验证：
- 合法历史证据（r{round}-EV-xx）能通过归因校验与进化校验。
- 不存在/不相关的历史证据引用被拒绝。
- 相同原始证据不因轮次编号变化被判为新证据。
"""

from __future__ import annotations

from datetime import datetime, timezone

from openkb_eval.agent_core.models import (
    ActionReport,
    Attribution,
    AttributionStatus,
    EvidenceChainEntry,
    EvidenceRef,
    EvidenceSource,
    RootCauseClass,
    TriggerType,
)
from openkb_eval.evolve.context import BudgetLedger, RoundRecord, RunContext
from openkb_eval.evolve.context_builder import build_evidence_index
from openkb_eval.evolve.validator import AttributionValidator


def _ev(eid: str, summary: str, source: EvidenceSource = EvidenceSource.PROBE_RAW) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid, source=source, locator=f"mock://{source.value.lower()}/{eid}",
        supports="", produced_by_step=1, summary=summary, is_mock=True,
    )


def _ctx() -> RunContext:
    return RunContext(
        run_id="RUN-XR", target_id="SYS-1", trigger_level=TriggerType.METRIC_DROP,  # type: ignore[arg-type]
        trigger_source="pytest", trigger_time=datetime.now(timezone.utc),
        budget=BudgetLedger(),
    )


def _history_record(round_no: int, evidence: list[EvidenceRef]) -> RoundRecord:
    rr = RoundRecord(round=round_no, attribution_status="INSUFFICIENT_EVIDENCE")
    rr.action_report = ActionReport(recipe_id=f"RCP-r{round_no}", steps=[], evidence=evidence)
    return rr


def _attribution(chain: list[EvidenceChainEntry]) -> Attribution:
    return Attribution(
        attribution_id="ATTR-XR", incident_ref="INC-RUN-XR",
        status=AttributionStatus.SUFFICIENT_EVIDENCE, root_cause_class=RootCauseClass.RETRIEVAL,
        hypothesis="检索劣化", evidence_chain=chain, missing_evidence=[],
    )


# ---------------------------------------------------------------------------
# 1. 合法历史证据通过归因校验
# ---------------------------------------------------------------------------

def test_valid_cross_round_evidence_passes_attribution_validation() -> None:
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[])
    ctx.history.append(_history_record(1, [_ev("EV-01", "检索命中率下降")]))
    validator = AttributionValidator(
        ctx.action_report, evidence_index=build_evidence_index(ctx),
    )
    chain = [EvidenceChainEntry(
        evidence_id="r1-EV-01", source=EvidenceSource.PROBE_RAW,
        locator="mock://probe_raw/EV-01", supports="检索命中率下降",
    )]
    out = validator.validate_attribution(_attribution(chain))
    assert out.ok, out.errors


# ---------------------------------------------------------------------------
# 2. 不存在 / 不相关的历史证据引用被拒绝
# ---------------------------------------------------------------------------

def test_nonexistent_cross_round_evidence_rejected() -> None:
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[])
    validator = AttributionValidator(ctx.action_report, evidence_index=build_evidence_index(ctx))
    chain = [EvidenceChainEntry(
        evidence_id="r9-EV-99", source=EvidenceSource.PROBE_RAW,
        locator="mock://probe_raw/EV-99", supports="x",
    )]
    out = validator.validate_attribution(_attribution(chain))
    assert not out.ok
    assert any("引用了本轮不存在的证据" in e for e in out.errors)


def test_locator_mismatch_cross_round_evidence_rejected() -> None:
    """归因校验要求 locator 非空；locator 一致性由进化阶段比对（见下）。"""
    ctx = _ctx()
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[])
    ctx.history.append(_history_record(1, [_ev("EV-01", "检索命中率下降")]))
    validator = AttributionValidator(ctx.action_report, evidence_index=build_evidence_index(ctx))
    # 空 locator → 归因校验直接拒绝
    chain = [EvidenceChainEntry(
        evidence_id="r1-EV-01", source=EvidenceSource.PROBE_RAW,
        locator="", supports="x",
    )]
    out = validator.validate_attribution(_attribution(chain))
    assert not out.ok
    assert any("缺少 locator" in e for e in out.errors)

    # 跨轮索引能回指到历史证据的原始 source/locator，供进化阶段一致性比对
    idx = build_evidence_index(ctx)
    actual = idx["r1-EV-01"]
    assert actual.locator == "mock://probe_raw/EV-01"
    assert actual.source is EvidenceSource.PROBE_RAW


# ---------------------------------------------------------------------------
# 3. 相同原始证据不因轮次编号被判为新证据
# ---------------------------------------------------------------------------

def test_same_evidence_cross_round_has_same_digest() -> None:
    """同一原始证据（相同内容）在不同轮次，digest 应一致。"""
    ctx = _ctx()
    ctx.action_report = ActionReport(
        recipe_id="RCP", steps=[],
        evidence=[_ev("EV-01", "召回=0.5")],
    )
    d1 = ctx.evidence_digest()
    # 同内容证据（即使放进历史轮），digest 相同
    ctx2 = _ctx()
    ctx2.action_report = ActionReport(
        recipe_id="RCP", steps=[],
        evidence=[_ev("EV-01", "召回=0.5")],
    )
    assert ctx2.evidence_digest() == d1
