from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    EvalRecipe,
    EvidenceSource,
    RecipeStep,
    StepStatus,
    TriggerLevel,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.handoff_action_store import ActionScope, HandoffActionStore
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL
from openkb_eval.evolve.stages.action import ActionExecutionPolicy, ActionStage
from openkb_eval.evolve.tools.mock_tools import (
    CAPABILITY_SPEC,
    INJECT_SPEC,
    METRIC_RUN_SPEC,
    RETRIEVE_SPEC,
    MockAuditTool,
    MockRetrieveTool,
    UnimplementedTool,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(tmp_path / "handoff.sqlite")
    try:
        conn.executescript(DEFAULT_DDL.read_text(encoding="utf-8"))
        with conn:
            conn.execute(
                """INSERT INTO evolution_loop
                   (id, loop_code, level, trigger_desc, started_at)
                   VALUES (1,'loop-test','T2','Mock','2026-12-04')"""
            )
            conn.execute(
                """INSERT INTO event
                   (id, event_code, metric_code, metric_value, target_value, breach_value,
                    breach_desc, level, created_at)
                   VALUES (1,'event-test','test-metric',0.5,0.8,0.3,'Mock','T2','2026-12-04')"""
            )
            for round_number in (1, 2):
                conn.execute(
                    """INSERT INTO eval_recipe
                       (id, recipe_code, event_id, loop_id, round, version, intent, steps_json,
                        validation_status, created_at)
                       VALUES (?, ?, 1, 1, ?, ?, 'Mock', '[]', 'PASSED', '2026-12-04')""",
                    (round_number, f"plan-{round_number}", round_number, round_number),
                )
            for run_id, run_code in [(11, "probe-r1"), (12, "probe-r2"), (42, "metric-batch")]:
                conn.execute(
                    """INSERT INTO run
                       (id, run_code, adapter_code_snapshot, adapter_name_snapshot, level,
                        trigger_mode, status, created_at)
                       VALUES (?,?,'mock','Mock','T2','manual','completed','2026-12-04')""",
                    (run_id, run_code),
                )
        yield conn
    finally:
        conn.close()


def _scope(ctx: RunContext) -> ActionScope:
    return ActionScope(1, ctx.round, 10 + ctx.round)


def _step(step_id: int, tool: str, **params: Any) -> RecipeStep:
    return RecipeStep(
        step_id=step_id, tool=tool, params=params, purpose="Mock",
        expected_evidence="合成证据", stop_condition="返回",
    )


def _context(round_number: int, steps: list[RecipeStep]) -> RunContext:
    return RunContext(
        run_id="loop-test", target_id="target-mock", trigger_level=TriggerLevel.T2,
        trigger_source="manual", trigger_time=utcnow(), budget=BudgetLedger(),
        round=round_number,
        recipe=EvalRecipe(recipe_id=f"plan-{round_number}", incident_ref="event-test",
                          intent="Mock", steps=steps),
    )


class _Metric:
    spec = METRIC_RUN_SPEC

    def __init__(self, status: str = "MEASURABLE") -> None:
        self.status = status

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        pytest.fail("上下文指标调用应收到本轮的 ctx 和 step")

    def invoke_for_step(
        self, ctx: RunContext, step: RecipeStep, params: dict[str, Any],
    ) -> ToolOutput:
        assert params == step.params
        return ToolOutput(
            ok=True, evidence_source=EvidenceSource.METRIC_RESULT,
            payload={
                "status": self.status, "reason": "Mock 业务状态",
                "diagnostic_id": f"{ctx.run_id}-r{ctx.round}", "task_id": "metric-task",
                "batch_id": "metric-batch",
            },
        )


@pytest.fixture
def store(db: sqlite3.Connection, tmp_path: Path) -> HandoffActionStore:
    def metric_run_id(ctx: RunContext, output: ToolOutput) -> int | None:
        return 42 if output.payload.get("batch_id") == "metric-batch" else None

    result = HandoffActionStore(
        db, tmp_path / "evidence", _scope, metric_run_id=metric_run_id,
    )
    result.create_schema()
    return result


def test_saves_formal_evidence_and_unmapped_raw_payload_across_rounds(
    db: sqlite3.Connection, store: HandoffActionStore,
) -> None:
    registry = ToolRegistry()
    registry.register(MockAuditTool({"changelog": [{"revision": "mock-revision"}]}))
    registry.register(MockRetrieveTool({"chunks": [{"id": "mock-chunk"}]}))
    registry.register(_Metric())
    action = ActionStage(registry, step_observer=store)
    codes = []
    for round_number in (1, 2):
        ctx = _context(round_number, [
            _step(1, "probe.audit", scopes=["changelog"]),
            _step(2, "probe.retrieve", query="Mock"),
            _step(3, "metric.run", metric_id="test-metric"),
        ])
        assert action.run(ctx).status == "ACTION_OK"
        assert ctx.evidence[1].locator.startswith("mock://")
        code = store.evidence_codes(ctx)["EV-02"]
        codes.append(code)
        assert store.read_payload(code)["payload"]["chunks"] == [{"id": "mock-chunk"}]
    assert len(set(codes)) == 2
    assert db.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone()[0] == 6
    assert db.execute("SELECT COUNT(*) FROM handoff_evidence").fetchone()[0] == 6
    assert db.execute(
        "SELECT run_id, probe FROM probe_call ORDER BY id"
    ).fetchall() == [(11, "audit"), (11, "retrieve"), (12, "audit"), (12, "retrieve")]
    assert db.execute(
        """SELECT evidence_type, related_run_id FROM evidence
           ORDER BY evidence_type, related_run_id"""
    ).fetchall() == [("changelog", 11), ("changelog", 12), ("metric", 42), ("metric", 42)]
    assert db.execute(
        """SELECT diagnostic_id, task_id, batch_id, related_run_id FROM handoff_step_result
           WHERE tool = 'metric.run' ORDER BY recipe_id"""
    ).fetchall() == [
        ("loop-test-r1", "metric-task", "metric-batch", 42),
        ("loop-test-r2", "metric-task", "metric-batch", 42),
    ]
    for ref, digest in db.execute("SELECT payload_ref,payload_digest FROM evidence"):
        assert hashlib.sha256(Path(ref).read_bytes()).hexdigest() == digest
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    ref = db.execute(
        "SELECT payload_ref FROM handoff_evidence WHERE evidence_code = ?", (codes[0],),
    ).fetchone()[0]
    Path(ref).write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="摘要"):
        store.read_payload(codes[0])


@pytest.mark.parametrize(
    ("business_status", "step_status", "terminal"),
    [
        ("N_A", StepStatus.NOT_SUPPORTED, AgentRunTerminalState.NOT_SUPPORTED),
        ("UNCERTAIN", StepStatus.UNCERTAIN, AgentRunTerminalState.INSUFFICIENT_EVIDENCE),
        ("FAILED", StepStatus.FAILED, AgentRunTerminalState.EXEC_FAILED),
    ],
)
def test_metric_business_failure_has_a_step_and_no_evidence(
    db: sqlite3.Connection, store: HandoffActionStore,
    business_status: str, step_status: StepStatus, terminal: AgentRunTerminalState,
) -> None:
    registry = ToolRegistry()
    registry.register(_Metric(business_status))
    ctx = _context(1, [_step(1, "metric.run", metric_id="test-metric")])
    assert ActionStage(registry, step_observer=store).run(ctx).terminal_state is terminal
    result = json.loads(db.execute("SELECT result_json FROM handoff_step_result").fetchone()[0])
    assert result["status"] == step_status.value
    assert result["error_code"] == business_status
    assert result["error_message"] == "Mock 业务状态"
    assert ctx.evidence == []
    assert db.execute("SELECT COUNT(*) FROM handoff_evidence").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM probe_call").fetchone()[0] == 0


class _ProbeFailures:
    spec = RETRIEVE_SPEC

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        self.calls += 1
        if params["query"] == "Mock 未声明":
            raise ToolCallFailed(
                "Mock 目录未声明该能力", probe=self.spec.name, error_code="1004",
                detail={"is_mock": True, "request_started": False},
            )
        rejected = params["query"] == "Mock 4xx"
        raise ToolCallFailed(
            "Mock 失败", probe=self.spec.name, error_code="1001",
            detail={
                "retryable": not rejected, "is_mock": True,
                "http_status": 400 if rejected else None,
                "call_id": f"call-{self.calls}", "trace_id": f"trace-{self.calls}",
            },
        )


def test_each_probe_attempt_has_its_own_row_and_rejections_have_no_probe_call(
    db: sqlite3.Connection, store: HandoffActionStore,
) -> None:
    registry = ToolRegistry()
    registry.register(_ProbeFailures())
    for spec in (CAPABILITY_SPEC, INJECT_SPEC):
        tool = UnimplementedTool()
        tool.spec = spec
        registry.register(tool)
    ctx = _context(1, [
        _step(1, "probe.retrieve", query="Mock timeout"),
        _step(2, "probe.retrieve", query="Mock 4xx"),
        _step(3, "probe.capability"),
        _step(4, "probe.inject", docs=[]),
        _step(5, "unregistered.tool"),
        _step(6, "probe.retrieve", query="Mock 未声明"),
    ])
    action = ActionStage(
        registry, step_observer=store,
        policy=ActionExecutionPolicy(max_attempts=2, retry_delay_ms=1, max_retry_delay_ms=1),
    )
    assert action.run(ctx).terminal_state is AgentRunTerminalState.EXEC_FAILED
    assert db.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone()[0] == 6
    assert db.execute(
        """SELECT s.step_id, a.attempt, a.call_id, a.http_status, p.status, p.retry_count,
                  p.trace_id
           FROM handoff_step_result s JOIN handoff_probe_attempt a ON a.step_result_id = s.id
           JOIN probe_call p ON p.id = a.probe_call_id ORDER BY s.step_id, a.attempt"""
    ).fetchall() == [
        (1, 1, "call-1", None, "retry", 0, "trace-1"),
        (1, 2, "call-2", None, "timeout", 1, "trace-2"),
        (2, 1, "call-3", 400, "error", 0, "trace-3"),
    ]


def test_db_rollback_and_payload_cleanup_preserve_prior_commits(
    db: sqlite3.Connection, store: HandoffActionStore,
) -> None:
    registry = ToolRegistry()
    registry.register(MockAuditTool({"changelog": [{"revision": "stable"}]}))
    action = ActionStage(registry, step_observer=store)
    recipe = [_step(1, "probe.audit", scopes=["changelog"])]
    ctx = _context(1, recipe)
    action.run(ctx)
    db.commit()
    store.commit_payloads()
    original = set(store.payload_dir.glob("*.json"))
    assert len(original) == 1
    ctx = _context(2, recipe)
    action.run(ctx)
    # 相同计划步骤不能覆盖现有往返记录。
    with pytest.raises(sqlite3.IntegrityError):
        action.run(ctx)
    assert store.write_error is not None
    assert len(list(store.payload_dir.glob("*.json"))) == 2
    db.rollback()
    store.rollback_payloads()
    assert store.write_error is None
    assert set(store.payload_dir.glob("*.json")) == original
    assert db.execute("SELECT recipe_id FROM handoff_step_result").fetchall() == [(1,)]
    assert db.execute("SELECT run_id FROM probe_call").fetchall() == [(11,)]
    assert action.run(ctx).status == "ACTION_OK"


def test_mock_cleanup_receipt_remains_open_across_failed_cleanup(
    db: sqlite3.Connection, store: HandoffActionStore,
) -> None:
    scope = ActionScope(1, 1, 11)
    receipt = "mock-receipt"
    assert db.execute("SELECT COUNT(*) FROM probe_call").fetchone()[0] == 0
    with pytest.raises(KeyError):
        store.complete_cleanup(scope, receipt, succeeded=True)
    store.open_cleanup(scope, receipt)
    db.commit()
    store.complete_cleanup(scope, receipt, succeeded=False)
    db.commit()
    query = "SELECT closed,residual,cleanup_attempts,closed_at FROM handoff_cleanup_record"
    assert db.execute(query).fetchall() == [(0, 1, 1, None)]
    with pytest.raises(ValueError, match="归属"):
        store.complete_cleanup(ActionScope(1, 2, 12), receipt, succeeded=True)
    store.complete_cleanup(scope, receipt, succeeded=True)
    store.complete_cleanup(scope, receipt, succeeded=True)
    store.open_cleanup(scope, receipt)
    row = db.execute(query).fetchone()
    assert row[:3] == (1, 0, 2)
    assert row[3]
    assert db.execute("SELECT COUNT(*) FROM probe_call").fetchone()[0] == 0
