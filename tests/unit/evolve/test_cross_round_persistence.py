"""A2-1 收尾整改：跨轮证据持久化闭环 + 历史证据范围校验。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.agent_core.models import (
    ActionReport,
    Attribution,
    AttributionStatus,
    EvidenceChainEntry,
    EvidenceRef,
    EvidenceSource,
    EvalRecipe,
    RecipeStep,
    RootCauseClass,
    TriggerType,
)
from openkb_eval.evolve.context import BudgetLedger, RoundRecord, RunContext
from openkb_eval.evolve.context_builder import build_evidence_index, build_history_incident_refs
from openkb_eval.evolve.handoff_action_store import ActionScope, HandoffActionStore
from openkb_eval.evolve.validator import AttributionValidator


def _ev(eid: str, summary: str, source: EvidenceSource = EvidenceSource.PROBE_RAW) -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid, source=source, locator=f"mock://{source.value.lower()}/{eid}",
        supports="", produced_by_step=1, summary=summary, is_mock=True,
    )


def _ctx(history_incident_ref: str | None = None) -> RunContext:
    ctx = RunContext(
        run_id="RUN-XR", target_id="SYS-1", trigger_level=TriggerType.METRIC_DROP,  # type: ignore[arg-type]
        trigger_source="pytest", trigger_time=datetime.now(timezone.utc),
        budget=BudgetLedger(),
    )
    ctx.incident = None  # type: ignore[assignment]
    if history_incident_ref is not None:
        rr = RoundRecord(round=1, attribution_status="INSUFFICIENT_EVIDENCE")
        rr.action_report = ActionReport(recipe_id="RCP-r1", steps=[], evidence=[_ev("EV-01", "检索命中率下降")])
        rr.recipe = EvalRecipe(
            recipe_id="RCP-r1", incident_ref=history_incident_ref, intent="",
            steps=[RecipeStep(
                step_id=1, tool="probe.retrieve", params={}, purpose="检索",
                expected_evidence="片段", stop_condition="返回即停",
            )],
            dataset_refs=[], rationale="",
        )
        ctx.history.append(rr)
    return ctx


def test_build_history_incident_refs() -> None:
    ctx = _ctx("INC-CURRENT")
    assert build_history_incident_refs(ctx) == {1: "INC-CURRENT"}


def test_evidence_index_cross_round_has_unique_keys() -> None:
    ctx = _ctx("INC-CURRENT")
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[_ev("EV-01", "检索命中率下降")])
    idx = build_evidence_index(ctx)
    assert set(idx) == {"EV-01", "r1-EV-01"}


def test_attribution_validator_accepts_cross_round_evidence() -> None:
    ctx = _ctx("INC-CURRENT")
    ctx.action_report = ActionReport(recipe_id="RCP", steps=[], evidence=[])
    validator = AttributionValidator(ctx.action_report, evidence_index=build_evidence_index(ctx))
    chain = [EvidenceChainEntry(
        evidence_id="r1-EV-01", source=EvidenceSource.PROBE_RAW,
        locator="mock://probe_raw/EV-01", supports="检索命中率下降",
    )]
    attr = Attribution(
        attribution_id="ATTR-X", incident_ref="INC-CURRENT",
        status=AttributionStatus.SUFFICIENT_EVIDENCE, root_cause_class=RootCauseClass.RETRIEVAL,
        hypothesis="h", evidence_chain=chain, missing_evidence=[],
    )
    out = validator.validate_attribution(attr)
    assert out.ok, out.errors


def test_history_incident_ref_mismatch_is_detectable() -> None:
    ctx = _ctx("INC-OTHER")
    refs = build_history_incident_refs(ctx)
    assert refs == {1: "INC-OTHER"}
    assert refs[1] != "INC-CURRENT"


def test_evidence_codes_cross_round_via_store(tmp_path: Path) -> None:
    db = tmp_path / "e.sqlite"
    with closing(sqlite3.connect(str(db))) as conn:
        conn.executescript(
            """
            CREATE TABLE eval_recipe (id INTEGER PRIMARY KEY, loop_id INTEGER, round INTEGER);
            CREATE TABLE handoff_step_result (
                id INTEGER PRIMARY KEY, recipe_id INTEGER, step_id INTEGER, tool TEXT
            );
            CREATE TABLE handoff_evidence (
                evidence_code TEXT PRIMARY KEY, local_evidence_id TEXT,
                step_result_id INTEGER, evidence_id INTEGER, source TEXT,
                payload_ref TEXT, payload_digest TEXT
            );
            INSERT INTO eval_recipe(id, loop_id, round) VALUES (1, 10, 1), (2, 10, 2);
            INSERT INTO handoff_step_result(id, recipe_id, step_id, tool) VALUES (1, 1, 1, 'probe.retrieve'), (2, 2, 1, 'probe.retrieve');
            INSERT INTO handoff_evidence VALUES
              ('RUN-XR-r1-EV-01', 'EV-01', 1, NULL, 'PROBE_RAW', 'x', 'x'),
              ('RUN-XR-r2-EV-01', 'EV-01', 2, NULL, 'PROBE_RAW', 'x', 'x');
            """
        )
        store = HandoffActionStore(conn, tmp_path / "p", lambda ctx: ActionScope(10, 2, 0))
        ctx = RunContext(
            run_id="RUN-XR", target_id="SYS-1", trigger_level=TriggerType.METRIC_DROP,  # type: ignore[arg-type]
            trigger_source="pytest", trigger_time=datetime.now(timezone.utc),
            budget=BudgetLedger(), max_rounds=2,
        )
        ctx.round = 2
        codes = store.evidence_codes(ctx)
        assert codes == {
            "EV-01": "RUN-XR-r2-EV-01",
            "r1-EV-01": "RUN-XR-r1-EV-01",
        }
