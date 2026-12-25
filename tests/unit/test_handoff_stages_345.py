"""阶段三/四/五：口径与目标线、会签归档、报告/流水/健康度。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.agent_core.models import (
    ChangeProposal,
    DatasetRef,
    MetricResultStatus,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    TriggerLevel,
)
from openkb_eval.evolve import proposal_lifecycle, proposal_verification
from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_catalog_store import (
    DefinitionGap,
    definition_row,
    load_metric_definitions,
    target_rows,
)
from openkb_eval.evolve.handoff_closeout import HandoffCloseout
from openkb_eval.evolve.handoff_report_store import (
    probe_health_rows,
    report_for_run,
    run_log_entries,
)
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL, initialize_v12
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ImplementationReceipt,
    RollbackReceipt,
)
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.t0_solver import load_registry_from_json
from openkb_eval.evolve.tools.handoff_metric import AsyncMockMetricRunTool, MockMetricTaskService
from openkb_eval.evolve.verification_metric import (
    VerificationCycle,
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(tmp_path / "v13.sqlite")
    try:
        initialize_v12(conn, DEFAULT_DDL)
        yield conn
    finally:
        conn.close()


def _definitions() -> dict[str, dict[str, Any]]:
    return load_metric_definitions("config/metric_definitions.json")


def _capabilities() -> dict[str, Any]:
    """注册表用页面别名，口径用规范编码；测试侧与生产同口径先归一。"""
    from openkb_eval.evolve.metric_ids import to_code

    snapshot = load_registry_from_json("config/metric_registry.json")
    return {to_code(item.metric_id): item for item in snapshot.metrics}


def _ruleset():
    return FileRuleRepository(DEFAULT_RULES).load_active()


# -- 阶段三：口径与目标线 ----------------------------------------------------


def test_definition_requires_registry_capability() -> None:
    definitions = _definitions()
    row = definition_row(definitions["recall_in_domain"], None)
    assert isinstance(row, DefinitionGap)
    assert "注册表未收录" in row.reason
    # 别名归一后可以命中注册表能力。
    assert not isinstance(
        definition_row(definitions["recall_in_domain"], _capabilities()["recall_in_domain"]),
        DefinitionGap,
    )


def test_definition_row_maps_full_five_elements() -> None:
    definitions = _definitions()
    code, values = definition_row(definitions["recall_in_domain"], _capabilities()["recall_in_domain"])
    assert code == "recall_in_domain"
    # (name, layer, dimension, formula, formula_source, probes, backend, levels, ...)
    assert values[1:3] == ("M1", "quality")
    assert "REQ-M1-01" in values[4]
    assert values[6] == "deterministic"
    assert values[7] == '["T1", "T2", "T3"]'


def test_definition_rejects_missing_formula() -> None:
    broken = {
        "metric_code": "recall_in_domain", "name": "同域", "layer": "M1",
        "dimension": "quality", "formula": "", "formula_source": "x", "depends_probes": [],
    }
    row = definition_row(broken, _capabilities()["recall_in_domain"])
    assert isinstance(row, DefinitionGap) and "formula" in row.reason


def test_target_rows_only_from_absolute_thresholds() -> None:
    rows = target_rows(_ruleset())
    assert {row["metric_code"] for row in rows} == {"extraction_hallucination"}
    assert rows[0]["target_relation"] == "lte"


def test_upsert_definitions_and_targets(db: sqlite3.Connection) -> None:
    from openkb_eval.evolve.handoff_run_store import HandoffRunStore

    db.execute("BEGIN IMMEDIATE")
    store = HandoffRunStore(
        db, run_id="RUN-CATALOG", target_id="hnu_grad", level=TriggerLevel.T2,
        llm_call_limit=5, probes=("audit",),
    )
    gaps = store.upsert_metric_definitions(_definitions(), _capabilities())
    written = store.upsert_metric_targets(
        target_rows(_ruleset()), system_id=store.system_id, effective_from="2026-12-15",
    )
    # 第二次登记同一生效时刻不重复插入。
    again = store.upsert_metric_targets(
        target_rows(_ruleset()), system_id=store.system_id, effective_from="2026-12-15",
    )
    db.execute("COMMIT")
    # 注册表只有三项指标；recall_summary / ndcg 未收录就明确留缺口，不硬写。
    assert sorted(gap.split(":")[0] for gap in gaps) == ["ndcg", "recall_summary"]
    assert all("注册表未收录" in gap for gap in gaps)
    assert written == 1 and again == 0
    assert db.execute("SELECT COUNT(*) FROM metric_definition").fetchone()[0] == 3
    assert db.execute(
        "SELECT metric_code, target_relation FROM metric_target"
    ).fetchall() == [("extraction_hallucination", "lte")]


# -- 阶段三/五：报告、流水、健康度 -------------------------------------------


def _run_with_catalog(
    db: sqlite3.Connection, run_id: str = "RUN-FULL", required_signatures: int | None = None,
):
    runtime = HandoffEvolutionRuntime(
        db, Path(db.execute("PRAGMA database_list").fetchone()[2]).parent / "payloads",
        required_signatures=required_signatures,
    )
    scenario = load_scenario(DEFAULT_SCENARIO)
    metric = AsyncMockMetricRunTool(
        MockMetricTaskService(scenario["metrics"]), sleep=lambda _: None,
    )
    return runtime.run(
        scenario, run_id=run_id, metric_tool=metric,
        metric_definitions=_definitions(), metric_capabilities=_capabilities(),
        metric_targets=target_rows(_ruleset()),
    )


def test_full_mock_run_writes_report_log_and_health(db: sqlite3.Connection) -> None:
    result = _run_with_catalog(db)
    assert result.log.terminal_state.value == "COMPLETED"

    report = db.execute(
        "SELECT report_code, report_type, verdict, exit_code, status FROM report"
    ).fetchone()
    assert report == ("R5-RUN-FULL", "R5", "red_1", 1, "published")
    bound = db.execute(
        """SELECT e.evidence_type FROM report_evidence re JOIN evidence e ON e.id = re.evidence_id
           ORDER BY re.seq"""
    ).fetchall()
    assert [row[0] for row in bound] == ["changelog", "metric"]

    stages = db.execute(
        "SELECT level, message FROM run_log ORDER BY seq"
    ).fetchall()
    assert [row[0] for row in stages] == ["info"] * 5
    assert stages[0][1].startswith("PERCEIVING r1 INCIDENT")
    assert stages[-1][1].startswith("EVOLVING r1 QUEUED")

    health = db.execute(
        "SELECT probe, call_total, success_rate, degraded FROM adapter_probe_health ORDER BY probe"
    ).fetchall()
    assert health == [("audit", 1, 1.0, 0), ("retrieve", 1, 1.0, 0)]


def test_no_incident_run_reports_pass_without_evidence(db: sqlite3.Connection) -> None:
    runtime = HandoffEvolutionRuntime(db, Path(db.execute("PRAGMA database_list").fetchone()[2]).parent / "p2")
    scenario = load_scenario(DEFAULT_SCENARIO)
    # 把指标改成远高于阈值，避免命中规则。
    for sample in scenario["metric_samples"]:
        for point in sample["points"]:
            point["value"] = 0.99
    result = runtime.run(scenario, run_id="RUN-NOINC")
    assert result.log.terminal_state.value == "NO_INCIDENT"
    assert db.execute("SELECT verdict, exit_code FROM report").fetchone() == ("pass", 0)
    assert db.execute("SELECT COUNT(*) FROM report_evidence").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM adapter_probe_health").fetchone()[0] == 0


def test_run_log_projection_uses_whitelisted_note_text() -> None:
    from openkb_eval.agent_core.models import AgentRunLog, RunLogNote, StageName

    class _Log:
        stages = []
        notes = [RunLogNote(stage=StageName.PERCEIVING, message="说明已省略")]

    entries = run_log_entries(_Log())
    assert entries[0]["message"] == "PERCEIVING 说明已省略"


def test_probe_health_handles_no_calls(db: sqlite3.Connection) -> None:
    assert probe_health_rows(db, (999,)) == []
    assert probe_health_rows(db, ()) == []


# -- 阶段四：会签与归档 ------------------------------------------------------


def _running(db: sqlite3.Connection, required_signatures: int | None = None):
    result = _run_with_catalog(db, run_id="RUN-CLOSE", required_signatures=required_signatures)
    return result


def test_closeout_writes_dual_signature_and_archive(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 12, 15, tzinfo=timezone.utc)
    now = start
    monkeypatch.setattr(proposal_lifecycle, "utcnow", lambda: now)
    monkeypatch.setattr(proposal_verification, "utcnow", lambda: now)
    _running(db, required_signatures=2)

    notices: list[ImplementationReceipt] = []

    def lookup_receipt(request):
        receipt = ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref=f"receipt:{request.request_id}", status="APPLIED",
            before_version="v1", after_version="v2", effective_at=start,
        )
        notices.append(receipt)
        return receipt

    # 基线的 target/is_mock 必须与提案提交时一致（Mock 场景为 SYS-MOCK-001 / True）。
    scope = VerificationScope(
        target_id="SYS-MOCK-001", adapter_id="hnu-live", track="PRIVATE",
        datasets=(DatasetRef(dataset_id="QA-D2", dataset_version="v2.4.0"),),
        sampling_ref="first:count=20:seed=0",
    )
    baseline = VerificationMetricBatch(
        task_id="baseline-task", batch_id="baseline-batch", scope=scope,
        system_version="v1", measured_at=start - timedelta(hours=1),
        metrics=(VerificationMetricResult(
            metric_id="recall_cross_domain", metric_version="v1", unit="ratio",
            status=MetricResultStatus.MEASURABLE, value=0.7, sample_size=20,
            result_ref="mock://baseline/result",
        ),),
        is_mock=True,
    )

    def retest_lookup(request: VerificationRequest) -> VerificationMetricBatch:
        return baseline.model_copy(update={
            "task_id": request.task_id, "batch_id": f"batch:{request.cycle.cycle_id}",
            "measured_at": now, "system_version": "v2", "retest": request.binding,
        })

    closeout = HandoffCloseout(
        db,
        approval_role=lambda actor, _sub: actor if actor in {"rev1", "rev2"} else None,
        lookup_receipt=lookup_receipt,
        read_baseline=lambda _actor, _sub: baseline,
        submit_retest=lambda request: f"task:{request.binding.request_id}",
        lookup_retest=retest_lookup,
        required_signatures=2,
    )
    ref = closeout.pending()[0].proposal_ref
    assert closeout.approve(ref, [
        ("rev1", ApprovalDecision.APPROVE, None),
        ("rev2", ApprovalDecision.APPROVE, None),
    ]) == "approved"
    assert db.execute(
        "SELECT approval_role, approver FROM change_approval ORDER BY id"
    ).fetchall() == [("first", "rev1"), ("second", "rev2")]

    closeout.implement(ref, actor_id="executor", request_id="impl-1")
    cycles = [(start, start + timedelta(seconds=2)), (start + timedelta(seconds=4), start + timedelta(seconds=6))]
    closeout.open_observation(
        ref, actor_id="rev1", baseline_task_id="baseline-task",
        baseline_batch_id="baseline-batch", metric_ids=["recall_cross_domain"],
        cycles=cycles,
    )
    for index, (_, ends) in enumerate(cycles, start=1):
        now = ends - timedelta(seconds=1)
        closeout.collect_cycle(ref, actor_id="rev1", cycle_id=f"observation-{index}")

    now = cycles[-1][1]
    archive = closeout.close(
        ref, actor_id="rev1", verdict=ProposalStatus.CONFIRMED, reason="两周期复测达标",
    )
    assert archive is not None and archive["verdict"] == "gain_confirmed"
    assert db.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0] == 1
    event_types = [item["event_type"] for item in closeout.history(ref)]
    assert event_types[:2] == ["APPROVAL", "APPROVAL"]
    assert event_types.count("IMPLEMENTATION") == 2
    # VERIFICATION 覆盖：权限方案、启动观察、逐周期 OBSERVATION 与最终判定。
    assert event_types.count("VERIFICATION") >= 4
    assert event_types[-1] == "VERIFICATION"
    assert closeout.history(ref)[-1]["resulting_status"] == "CONFIRMED"

    # 撤销回执写回后，归档 rollback_at 同步。
    def execute_rollback(request) -> RollbackReceipt:
        return RollbackReceipt(
            implementation_event_ref=request.implementation_event_ref,
            authorization_ref=request.authorization_ref, receipt_ref="rollback-1",
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            status="SUCCEEDED", before_version=request.before_version,
            after_version=request.restore_version, executed_at=now,
            request_id=request.request_id,
        )

    rolled = closeout.rollback(
        ref, actor_id="executor", request_id="rb-1", authorization_ref="auth-1",
        reason="回归观察", execute=execute_rollback,
    )
    assert rolled is not None and rolled["rollback_at"] is not None


def test_report_mapping_for_unclosed_states() -> None:
    class _Log:
        terminal_state = type("S", (), {"value": "INSUFFICIENT_EVIDENCE"})()
        perception = None

    projection = report_for_run(_Log(), run_code="RUN-X", loop_code="LOOP-X")
    assert projection.verdict == "generating"
    assert projection.exit_code is None
    assert projection.report_code == "R5-RUN-X"


def test_change_proposal_defaults_are_not_used_for_targets() -> None:
    """``down_by_pp`` 等相对规则不应被翻译成目标线。"""
    assert all(row["target_relation"] in {"gte", "lte"} for row in target_rows(_ruleset()))
    assert ChangeProposal.__name__ and RiskLevel.MEDIUM and ProposalType.TARGET_DATA
