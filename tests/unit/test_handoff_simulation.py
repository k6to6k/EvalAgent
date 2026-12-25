"""Verify the assembled Mock run against the handoff v1.2 schema."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from openkb_eval.agent_core.models import AgentRunTerminalState, TriggerLevel
from openkb_eval.agent_core.persistence import DuplicateRunLogError
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.tools.handoff_metric import AsyncMockMetricRunTool, MockMetricTaskService
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import ROUTES


@pytest.fixture
def runtime(tmp_path):
    with closing(sqlite3.connect(tmp_path / "eval.sqlite")) as db:
        yield HandoffEvolutionRuntime(db, tmp_path / "payloads")


def _metric(scenario, *, pending_polls=1):
    service = MockMetricTaskService(scenario["metrics"], pending_polls=pending_polls)
    return AsyncMockMetricRunTool(service, sleep=lambda _: None), service


def _insufficient(scenario):
    scenario["attribution"]["attribution"].update(
        status="INSUFFICIENT_EVIDENCE",
        root_cause_class=None,
        evidence_chain=[],
        needs_further_probe=True,
        proposed_checks=["再调用 probe.retrieve 核对来源分布"],
    )
    scenario["attribution"]["change_proposals"] = []


def test_five_stage_run_archives_linked_products(runtime):
    db = runtime.connection
    data = load_scenario(DEFAULT_SCENARIO)
    metric, service = _metric(data)
    result = runtime.run(data, run_id="RUN-OK", metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert [outcome.status for outcome in result.stage_outcomes] == [
        "INCIDENT", "PLAN_OK", "ACTION_OK", "ATTRIBUTED", "QUEUED",
    ]
    assert [call["operation"] for call in service.calls] == ["create", "poll", "poll", "result"]
    event, trigger_id, value, target, breach = db.execute(
        "SELECT id, run_id, metric_value, target_value, breach_value FROM event"
    ).fetchone()
    assert (value, target, breach) == pytest.approx((0.778, 0.812, -0.034))
    loop, stage, plan_ref = db.execute(
        "SELECT id, stage_status, plan_ref FROM evolution_loop WHERE event_id = ?", (event,),
    ).fetchone()
    assert (stage, plan_ref) == ("waiting_approval", "RUN-OK-r1-v1")
    recipe_id, plan = db.execute(
        "SELECT id, steps_json FROM eval_recipe WHERE loop_id = ? AND validation_status = 'PASSED'",
        (loop,),
    ).fetchone()
    assert [step["tool"] for step in json.loads(plan)] == ["probe.audit", "metric.run", "probe.retrieve"]
    formal, status, chain = db.execute(
        "SELECT id, status, evidence_chain_json FROM attribution_record"
    ).fetchone()
    assert status == "SUFFICIENT_EVIDENCE"
    entries = json.loads(chain)
    assert [item["evidence_id"] for item in entries] == ["EV-01", "EV-02"]
    assert all(item["evidence_code"] for item in entries)
    assert db.execute("SELECT status, attribution_id FROM change_request").fetchall() == [
        ("pending", formal),
    ]
    assert db.execute("SELECT COUNT(*) FROM handoff_proposal_queue").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM proposal_lifecycle_event").fetchone()[0] == 0
    diagnostic, task, batch, metric_batch_id, saved_batch = db.execute(
        """
        SELECT s.diagnostic_id, s.task_id, s.batch_id, r.id, r.run_code
        FROM handoff_step_result AS s JOIN run AS r ON r.id = s.related_run_id
        WHERE s.tool = 'metric.run' AND s.recipe_id = ?
        """,
        (recipe_id,),
    ).fetchone()
    assert diagnostic == "RUN-OK-r1"
    assert saved_batch == batch
    assert len({diagnostic, task, batch}) == 3
    probes = db.execute(
        """
        SELECT s.step_id, c.probe, c.run_id FROM handoff_step_result AS s
        JOIN handoff_probe_attempt AS a ON a.step_result_id = s.id
        JOIN probe_call AS c ON c.id = a.probe_call_id ORDER BY s.step_id
        """
    ).fetchall()
    assert [(step_id, probe) for step_id, probe, _ in probes] == [(1, "audit"), (3, "retrieve")]
    assert len({trigger_id, metric_batch_id, probes[0][2]}) == 3
    assert db.execute("SELECT related_run_id FROM evidence WHERE evidence_type = 'metric'").fetchone() == (
        metric_batch_id,
    )
    files = db.execute("SELECT payload_ref, payload_digest FROM handoff_evidence").fetchall()
    assert len(files) == 3
    for path, digest in files:
        assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == digest
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(DuplicateRunLogError):
        runtime.run(data, run_id="RUN-OK", metric_tool=metric)
    assert db.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0] == 1


def test_proposal_citing_probe_retrieve_materializes_formal_evidence(runtime):
    """P0-3: proposal evidence may cite a probe artifact from the current round.

    The formal evidence table only accepts v1.3 types; probe.retrieve is archived
    as compare from its verified handoff payload at draft persistence time.
    """
    db = runtime.connection
    data = load_scenario(DEFAULT_SCENARIO)
    proposal = data["attribution"]["change_proposals"][0]
    proposal["evidence_chain"] = ["EV-01", "EV-02", "EV-03"]
    metric, _service = _metric(data)
    result = runtime.run(data, run_id="RUN-P03-EVIDENCE", metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert [outcome.status for outcome in result.stage_outcomes] == [
        "INCIDENT", "PLAN_OK", "ACTION_OK", "ATTRIBUTED", "QUEUED",
    ]
    formal = db.execute(
        "SELECT evidence_type, payload_ref, payload_digest FROM evidence "
        "WHERE evidence_code LIKE '%-EV-03'"
    ).fetchone()
    assert formal is not None and formal[0] == "compare"
    assert Path(formal[1]).is_file()
    assert hashlib.sha256(Path(formal[1]).read_bytes()).hexdigest() == formal[2]
    draft = db.execute(
        "SELECT payload, evidence_codes_json FROM handoff_proposal_draft"
    ).fetchone()
    change = db.execute(
        "SELECT status, evidence_chain_json FROM change_request"
    ).fetchone()
    assert change[0] == "pending" and json.loads(change[1]) == json.loads(draft[1])
    assert any(code.endswith("-EV-03") for code in json.loads(change[1]))
    linked = db.execute(
        "SELECT evidence_id FROM handoff_evidence WHERE evidence_code LIKE '%-EV-03'"
    ).fetchone()
    assert linked is not None and linked[0] is not None
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    # Restart/reopen: every cited code remains an index row with a verifiable payload.
    db_path = db.execute("PRAGMA database_list").fetchone()[2]
    with closing(sqlite3.connect(db_path)) as reopened:
        from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore

        store = FormalProposalStore(reopened)
        change_code, status, chain_json = reopened.execute(
            "SELECT chg_code, status, evidence_chain_json FROM change_request"
        ).fetchone()
        assert status == "pending"
        record = store.get(change_code)
        assert record is not None
        links = json.loads(chain_json)
        assert len(links) == 3 and len(set(links)) == 3
        for code in links:
            row = reopened.execute(
                "SELECT evidence_type, payload_ref, payload_digest FROM evidence "
                "WHERE evidence_code = ?", (code,),
            ).fetchone()
            assert row is not None and row[0] in {"metric", "changelog", "compare", "timing"}
            raw = Path(row[1]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == row[2]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("sample_size", 1100, "超出"),
        ("dataset_id", "UNKNOWN", "不在目录快照中"),
    ],
)
def test_failed_plan_versions_keep_body_and_errors(runtime, field, value, message):
    data = load_scenario(DEFAULT_SCENARIO)
    if field == "sample_size":
        data["plan"]["sampling_intent"][field] = value
    else:
        data["plan"]["dataset_refs"][0][field] = value
    result = runtime.run(data, run_id=f"RUN-INVALID-{field}")
    assert result.log.terminal_state is AgentRunTerminalState.PLAN_FAILED
    rows = runtime.connection.execute(
        """
        SELECT version, steps_json, validation_status, validation_errors_json
        FROM eval_recipe ORDER BY version
        """
    ).fetchall()
    assert [row[0] for row in rows] == [1, 2, 3]
    assert all(json.loads(steps) and status == "FAILED" and message in errors
               for _, steps, status, errors in rows)
    assert runtime.connection.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone()[0] == 0


def test_budget_exhausted_after_rejected_plan_reports_budget_status(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    data["plan"]["sampling_intent"]["sample_size"] = 1100

    result = runtime.run(data, run_id="RUN-REJECTED-PLAN-BUDGET", llm_call_limit=1)

    assert result.log.terminal_state is AgentRunTerminalState.BUDGET_EXCEEDED
    assert result.log.stages[-1].status == "BUDGET_EXCEEDED"
    assert result.log.stages[-1].phase_status == "BUDGET_EXCEEDED"
    assert result.log.total_cost.llm_calls == 1
    assert result.context.recipe is None
    assert result.stage_outcomes[-1].extra["recipe_ref"] == data["plan"]["recipe_id"]
    db = runtime.connection
    assert db.execute("SELECT validation_status FROM eval_recipe").fetchall() == [("FAILED",)]
    assert db.execute("SELECT plan_ref FROM evolution_loop").fetchone() == (None,)


def test_metric_na_does_not_make_proposal_evidence(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    data["metrics"]["recall_cross_domain"]["status"] = "N_A"
    metric, service = _metric(data)
    result = runtime.run(data, run_id="RUN-NA", metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert sum(call["operation"] == "create" for call in service.calls) == 1
    db = runtime.connection
    row = db.execute(
        "SELECT result_json FROM handoff_step_result WHERE tool = 'metric.run'"
    ).fetchone()
    assert json.loads(row[0])["status"] == "NOT_SUPPORTED"
    assert db.execute("SELECT COUNT(*) FROM evidence WHERE evidence_type = 'metric'").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM attribution_record").fetchone()[0] == 0
    stage_status, errors = db.execute(
        "SELECT stage_status, errors_json FROM handoff_attribution_observation"
    ).fetchone()
    assert stage_status == "INSUFFICIENT_EVIDENCE"
    assert any("EV-02" in error for error in json.loads(errors))
    assert db.execute("SELECT COUNT(*) FROM change_request").fetchone()[0] == 0


@pytest.mark.parametrize("status", ["EVIDENCE_CONFLICT", "UNRESOLVED"])
def test_valid_nonconclusive_attribution_body_is_preserved(runtime, status):
    data = load_scenario(DEFAULT_SCENARIO)
    _insufficient(data)
    data["attribution"]["attribution"].update(status=status, needs_further_probe=False)
    metric, _ = _metric(data)
    result = runtime.run(data, run_id=f"RUN-{status}", metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    saved_status, hypothesis, root = runtime.connection.execute(
        "SELECT status, hypothesis, root_cause_class FROM attribution_record"
    ).fetchone()
    assert (saved_status, hypothesis, root) == (
        status, data["attribution"]["attribution"]["hypothesis"], None,
    )


def test_attribution_value_domain_mismatch_is_observable(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    _insufficient(data)
    data["attribution"]["attribution"].update(
        status="UNRESOLVED", root_cause_class="CONFIG_PROMPT", needs_further_probe=False,
    )
    metric, _ = _metric(data)
    result = runtime.run(data, run_id="RUN-ATTR-MISMATCH", metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    root, error, source = runtime.connection.execute(
        """
        SELECT source_root_cause, errors_json, unprojected_json
        FROM handoff_attribution_observation
        """
    ).fetchone()
    assert root == "CONFIG_PROMPT"
    assert "SQLite v1.2" in error
    assert json.loads(source)["status"] == "UNRESOLVED"
    assert runtime.connection.execute("SELECT COUNT(*) FROM attribution_record").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("field", "different_value"),
    [("locator", "mock://different-source"), ("source", "CHANGE_LOG")],
)
def test_attribution_evidence_conflict_preserves_observation(runtime, field, different_value):
    data = load_scenario(DEFAULT_SCENARIO)
    data["attribution"]["attribution"]["evidence_chain"][0][field] = different_value
    metric, _ = _metric(data)

    result = runtime.run(data, run_id=f"RUN-ATTR-{field}", metric_tool=metric)

    assert [outcome.status for outcome in result.stage_outcomes[-2:]] == [
        "ATTRIBUTED", "NO_PROPOSAL_QUEUED",
    ]
    assert result.stage_outcomes[-1].extra["rejected"][0]["code"] == "PROPOSAL_INVALID"
    db = runtime.connection
    assert db.execute("SELECT COUNT(*) FROM attribution_record").fetchone() == (0,)
    assert db.execute("SELECT COUNT(*) FROM handoff_proposal_draft").fetchone() == (0,)
    assert db.execute("SELECT COUNT(*) FROM change_request").fetchone() == (0,)
    assert db.execute("SELECT attribution_class FROM event").fetchone() == (None,)
    attribution_id, errors, original = db.execute(
        "SELECT attribution_id, errors_json, unprojected_json FROM handoff_attribution_observation"
    ).fetchone()
    assert attribution_id is None
    assert json.loads(errors) == [f"证据 EV-01 的 {field} 与归档不一致"]
    assert json.loads(original)["evidence_chain"][0][field] == different_value


def test_stable_insufficient_evidence_keeps_two_rounds(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    _insufficient(data)
    metric, _ = _metric(data)
    result = runtime.run(data, run_id="RUN-STABLE", max_rounds=5, metric_tool=metric)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert len(result.context.history) == 2
    db = runtime.connection
    assert db.execute("SELECT round, version FROM eval_recipe ORDER BY round").fetchall() == [
        (1, 1), (2, 2),
    ]
    assert db.execute("SELECT round, status FROM attribution_record ORDER BY round").fetchall() == [
        (1, "INSUFFICIENT_EVIDENCE"), (2, "INSUFFICIENT_EVIDENCE"),
    ]
    assert db.execute("SELECT COUNT(DISTINCT evidence_code) FROM handoff_evidence").fetchone()[0] == 6
    assert db.execute(
        "SELECT diagnostic_id FROM handoff_step_result WHERE tool = 'metric.run' ORDER BY id"
    ).fetchall() == [("RUN-STABLE-r1",), ("RUN-STABLE-r2",)]


def test_second_round_queue_uses_its_attribution_and_batch(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    attributed = deepcopy(data["attribution"])
    _insufficient(data)

    class ScriptedMetric(AsyncMockMetricRunTool):
        def invoke_for_step(self, ctx, step, params):
            if ctx.round == 2:
                data["attribution"] = attributed
            return super().invoke_for_step(ctx, step, params)

    tool = ScriptedMetric(MockMetricTaskService(data["metrics"], pending_polls=0))
    result = runtime.run(data, run_id="RUN-TWO", max_rounds=3, metric_tool=tool)
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert result.context.round == 2
    db = runtime.connection
    assert db.execute(
        """
        SELECT a.round, c.status
        FROM change_request AS c JOIN attribution_record AS a ON a.id = c.attribution_id
        """
    ).fetchall() == [(2, "pending")]
    batches = db.execute(
        "SELECT diagnostic_id, batch_id FROM handoff_step_result WHERE tool = 'metric.run' ORDER BY id"
    ).fetchall()
    assert [row[0] for row in batches] == ["RUN-TWO-r1", "RUN-TWO-r2"]
    assert len({row[1] for row in batches}) == 2


def test_final_write_failure_rolls_back_sql_and_evidence(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    metric, _ = _metric(data)
    db = runtime.connection
    db.execute("""
        CREATE TRIGGER reject_run_log BEFORE UPDATE OF log_json ON handoff_run_link
        BEGIN SELECT RAISE(ABORT, 'Mock final write failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="Mock final write failure"):
        runtime.run(data, run_id="RUN-RETRY", metric_tool=metric)
    for table in (
        "event", "evolution_loop", "eval_recipe", "probe_call", "evidence", "change_request",
        "attribution_record", "handoff_proposal_queue", "run",
    ):
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert list(runtime.payload_dir.glob("*.json")) == []
    db.execute("DROP TRIGGER reject_run_log")
    assert runtime.run(data, run_id="RUN-RETRY", metric_tool=metric).context.queued_proposals


def test_step_write_failure_rolls_back_new_run_and_preserves_prior_files(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    metric, _ = _metric(data)
    runtime.run(data, run_id="RUN-PREVIOUS", metric_tool=metric)
    db = runtime.connection
    paths = {row[0] for row in db.execute("SELECT payload_ref FROM handoff_evidence")}
    db.execute("""
        CREATE TRIGGER reject_step BEFORE INSERT ON handoff_step_result WHEN NEW.step_id = 3
        BEGIN SELECT RAISE(ABORT, 'Mock step write failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="Mock step write failure"):
        runtime.run(data, run_id="RUN-REJECT", metric_tool=metric)
    assert db.execute("SELECT run_id FROM handoff_run_link").fetchall() == [("RUN-PREVIOUS",)]
    assert {str(path) for path in runtime.payload_dir.glob("*.json")} == paths


def test_no_incident_does_not_invent_event(runtime):
    data = load_scenario(DEFAULT_SCENARIO)
    for point in data["metric_samples"][0]["points"]:
        point["value"] = 0.85
    result = runtime.run(data, run_id="RUN-FLAT", trigger_level=TriggerLevel.T3)
    assert result.log.terminal_state is AgentRunTerminalState.NO_INCIDENT
    db = runtime.connection
    assert db.execute("SELECT COUNT(*) FROM event").fetchone()[0] == 0
    assert db.execute("SELECT event_id, level, terminal_state FROM evolution_loop").fetchone() == (
        None, "T3", "NO_INCIDENT",
    )
    with pytest.raises(ValueError, match="T2 和 T3"):
        runtime.run(data, run_id="RUN-T1", trigger_level=TriggerLevel.T1)


def test_http_mock_catalog_and_attempts_feed_same_runner(runtime):
    scenario = load_scenario(DEFAULT_SCENARIO)
    metric, _ = _metric(scenario)
    paths = []
    version = "1.3.0"
    routes = {
        ROUTES["probe.capability"][1]: {"probes": ["audit", "retrieve"], "modes": ["greybox"],
                                      "probe_version": version},
        ROUTES["probe.audit"][1]: {
            "latency_ms": 0, "changelog": scenario["audit"]["changelog"],
            "embedding_version": scenario["audit"]["embedding_version"],
        },
        ROUTES["probe.retrieve"][1]: {"latency_ms": 0, "chunks": scenario["retrieve"]["chunks"]},
    }

    def handle(request):
        path = request.url.path
        paths.append(path)
        if path == ROUTES["probe.audit"][1] and paths.count(path) == 1:
            return httpx.Response(503, text="Mock service unavailable")
        return httpx.Response(200, json={"ok": True, "probe_version": version, "data": routes[path]})

    with HttpxReadOnlyProbeTransport(
        "https://probe.mock", "mock-token", is_mock=True, transport=httpx.MockTransport(handle),
    ) as probe:
        tools = tuple(probe.bind_tool(f"probe.{name}") for name in sorted(probe.supported_probes()))
        assert [tool.spec.name for tool in tools] == ["probe.audit", "probe.capability", "probe.retrieve"]
        result = runtime.run(scenario, run_id="RUN-HTTP", metric_tool=metric, probe_tools=tools)
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert len(paths) == 4
    db = runtime.connection
    assert db.execute("SELECT probe, status FROM probe_call ORDER BY id").fetchall() == [
        ("audit", "retry"), ("audit", "ok"), ("retrieve", "ok"),
    ]
    assert db.execute("SELECT probes_available FROM adapter").fetchone()[0] == (
        '["audit", "capability", "retrieve"]'
    )


def test_cli_forwards_incident_db(tmp_path):
    pytest.importorskip("typer")
    from typer.testing import CliRunner

    from openkb_eval.agent_cli.main import app

    path = tmp_path / "legacy-incidents.sqlite"
    # 本地默认走真实联调；此处只验证 --incident-db 透传，显式加 --mock。
    # 本机 config/agent.yaml 是被忽略的本地配置，可能只覆盖专项规则；
    # 代入不存在的配置路径，固定回落到内置默认示例规则。
    result = CliRunner().invoke(
        app, ["demo", "--mock", "--incident-db", str(path),
              "--config", str(tmp_path / "no-such-agent-config.yaml")],
    )
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM incident").fetchone()[0] == 1
