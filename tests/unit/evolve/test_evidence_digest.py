"""「新证据」判定：按内容指纹而不是证据 ID 集合。

背景：`action.py` 按 step_id 编号证据（EV-01…），下一轮执行同样的计划必然产出
同样的 ID。若按 ID 集合判定「有无新证据」，多轮补查会在第一轮回边后立刻停止，
真实运行下多轮循环等于不存在。这里锁住三条：

1. 指纹对内容敏感（support / summary / locator / source 任一变化即变）；
2. 指纹对顺序与重复不敏感（同一组证据不同顺序得同一指纹）；
3. 同步骤重跑且内容相同时指纹不变——此时 Runner 应当判定「无新证据」并停止。
"""

from __future__ import annotations

from openkb_eval.agent_core.models import (
    ActionReport,
    EvidenceRef,
    EvidenceSource,
)
from openkb_eval.evolve.context import RunContext


def _ctx(evidence: list[EvidenceRef]) -> RunContext:
    from datetime import datetime, timezone

    from openkb_eval.agent_core.models import TriggerLevel
    from openkb_eval.evolve.context import BudgetLedger

    ctx = RunContext(
        run_id="RUN-DIGEST",
        target_id="SYS-1",
        trigger_level=TriggerLevel.T2,
        trigger_source="pytest",
        trigger_time=datetime.now(timezone.utc),
        budget=BudgetLedger(),
    )
    ctx.action_report = ActionReport(recipe_id="RCP-1", steps=[], evidence=evidence)
    return ctx


def _ev(
    eid: str = "EV-01",
    supports: str = "检索结果仅命中 1 篇 gold",
    summary: str = "recall=0.5",
    locator: str = "mock://probe.retrieve/step-1",
    source: EvidenceSource = EvidenceSource.PROBE_RAW,
) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid,
        source=source,
        locator=locator,
        supports=supports,
        produced_by_step=1,
        summary=summary,
        is_mock=True,
    )


def test_digest_is_stable_for_same_content() -> None:
    assert _ctx([_ev()]).evidence_digest() == _ctx([_ev()]).evidence_digest()


def test_digest_ignores_order() -> None:
    a, b = _ev("EV-01"), _ev("EV-02", supports="分桶统计", summary="bucket=old")
    assert _ctx([a, b]).evidence_digest() == _ctx([b, a]).evidence_digest()


def test_digest_changes_when_summary_changes() -> None:
    """同一步骤重跑、编号不变但返回内容变了 → 必须视为新证据。"""
    old = _ctx([_ev(summary="recall=0.5")])
    new = _ctx([_ev(summary="recall=0.8")])
    assert old.evidence_digest() != new.evidence_digest()


def test_digest_changes_when_supports_changes() -> None:
    assert _ctx([_ev(supports="A")]).evidence_digest() != _ctx([_ev(supports="B")]).evidence_digest()


def test_digest_changes_when_source_changes() -> None:
    probe = _ctx([_ev(source=EvidenceSource.PROBE_RAW)])
    metric = _ctx([_ev(source=EvidenceSource.METRIC_RESULT)])
    assert probe.evidence_digest() != metric.evidence_digest()


def test_digest_changes_when_locator_changes() -> None:
    assert _ctx([_ev(locator="a")]).evidence_digest() != _ctx([_ev(locator="b")]).evidence_digest()


def test_empty_evidence_has_empty_digest() -> None:
    assert _ctx([]).evidence_digest() == ""


def test_digest_is_short_and_hex() -> None:
    digest = _ctx([_ev()]).evidence_digest()
    assert len(digest) == 16
    int(digest, 16)  # 非法十六进制会抛 ValueError
