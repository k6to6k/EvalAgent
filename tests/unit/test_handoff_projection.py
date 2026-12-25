"""阶段一/二：真实身份与指标投影写入 v1.3 表。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    EvalRecipe,
    EvidenceSource,
    RecipeStep,
    TriggerLevel,
    TriggerType,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.agent_core.tool_result import ToolOutput
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.handoff_action_store import ActionScope, HandoffActionStore
from openkb_eval.evolve.handoff_projection import (
    ProjectionGap,
    case_result_rows,
    project_metric,
)
from openkb_eval.evolve.handoff_run_store import DEFAULT_DDL, HandoffRunStore, initialize_v12
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.catalog import static_catalog
from openkb_eval.evolve.stages.action import ActionStage
from openkb_eval.evolve.stages.perception import PerceptionInput
from openkb_eval.evolve.tools.handoff_metric import AsyncMockMetricRunTool, MockMetricTaskService
from openkb_eval.evolve.tools.metric_http import HttpDiagnosticMetricRunTool
from openkb_eval.evolve.tools.mock_tools import RETRIEVE_SPEC


def _real_payload(**overrides: object) -> dict:
    payload = {
        "metric_id": "recall_in_domain",
        "task_id": "task-1",
        "adapter_id": "hnu-live",
        "tested_system": "hnu_grad",
        "track": "PRIVATE",
        "value": 0.6111,
        "unit": "ratio",
        "status": "green",
        "reason": None,
        "sample": {"valid_count": 18, "total_count": 18, "excluded_count": 0, "scanned_count": 18},
        "confidence_interval": {"level": 0.95, "lower": 0.3794, "upper": 0.8429, "method": "wilson"},
        "qualification": {"reportable": False, "reason": "仅供本轮诊断使用"},
        "coverage": {"selected_count": 18, "successful_probe_count": 18,
                     "counted_count": 18, "complete": True},
        "record_kind": "diagnostic",
        "provenance": {"registry_version": "r1", "scoring_version": "s1",
                       "material_origin": "public-v1", "trigger_level": "T2", "judge_calls": 0},
        "batch_id": "BATCH-1",
        "metric_run_id": "recall_in_domain:QA-D1",
        "diagnostic_id": "RUN-X-r1",
        "datasets": [{"dataset_id": "QA-D1", "version": "hnu-v1",
                      "sampling_strategy": "first:count=20:seed=0", "selected_count": 18}],
        "evidence_refs": [],
        "scoring_evidence_refs": [],
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(tmp_path / "v13.sqlite")
    try:
        initialize_v12(conn, DEFAULT_DDL)
        with conn:
            conn.execute(
                """INSERT INTO event
                   (id, event_code, metric_code, metric_value, target_value, breach_value,
                    breach_desc, level, created_at)
                   VALUES (1,'EVT','recall_in_domain',0.5,0.8,0.3,'desc','T2','2026-12-15')"""
            )
        yield conn
    finally:
        conn.close()


def _store(db: sqlite3.Connection, tmp_path: Path, **kwargs) -> HandoffRunStore:
    db.execute("BEGIN IMMEDIATE")
    store = HandoffRunStore(
        db, run_id="RUN-REAL", target_id="hnu_grad", level=TriggerLevel.T2,
        llm_call_limit=10, probes=("audit", "retrieve"), **kwargs,
    )
    # 计划归属本次运行创建的 Loop：投影会校验 (loop_id, round, PASSED)。
    db.execute(
        """INSERT INTO eval_recipe
           (id, recipe_code, event_id, loop_id, round, version, intent, steps_json,
            validation_status, created_at)
           VALUES (1,'REC','1',?,1,1,'intent','[]','PASSED','2026-12-15')""",
        (store.loop_id,),
    )
    return store


def test_real_identity_has_no_mock_prefix(db: sqlite3.Connection, tmp_path: Path) -> None:
    store = _store(
        db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live",
        adapter_name="HNU", operator="agent",
    )
    db.execute("COMMIT")
    system = db.execute("SELECT system_code, operator FROM system").fetchone()
    adapter = db.execute("SELECT adapter_code, endpoint FROM adapter").fetchone()
    batches = db.execute("SELECT run_code FROM run ORDER BY id").fetchall()
    loop = db.execute("SELECT trigger_desc, level FROM evolution_loop WHERE id = ?",
                      (store.loop_id,)).fetchone()
    assert system == ("hnu_grad", "agent")
    assert adapter == ("hnu-live", "probe://hnu_grad")
    assert batches[0][0] == "RUN-REAL-BASELINE"
    assert loop == ("metric_drop", "T2")


def test_real_probe_batch_and_metric_batch_names(db: sqlite3.Connection, tmp_path: Path) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    batch = store.probe_batch(1)
    assert db.execute("SELECT run_code FROM run WHERE id = ?", (batch,)).fetchone()[0] == (
        "ACTION-RUN-REAL-r1"
    )
    assert db.execute("SELECT adapter_name_snapshot FROM run WHERE id = ?", (batch,)).fetchone()[0] == (
        "hnu-live"
    )
    db.execute("COMMIT")


def test_mock_identity_unchanged(db: sqlite3.Connection, tmp_path: Path) -> None:
    _store(db, tmp_path)
    db.execute("COMMIT")
    assert db.execute("SELECT system_code FROM system").fetchone()[0] == "MOCK-HANDOFF-hnu_grad"
    assert db.execute("SELECT endpoint FROM adapter").fetchone()[0] == "mock://handoff"
    assert db.execute("SELECT operator FROM run").fetchone()[0] == "mock-handoff"


def test_project_metric_maps_real_payload(db: sqlite3.Connection, tmp_path: Path) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    batch = store.metric_batch("BATCH-1")
    metric_id = store.project_metric_result(
        recipe_id=1, round_no=1, batch_run_id=batch, payload=_real_payload(),
        total_cases=44,
        case_rows=[
            {"case_code": "c1", "result": "pass", "hit_count": 1, "gold_count": 1, "score": 1.0},
            {"case_code": "c2", "result": "fail", "hit_count": 0, "gold_count": 2, "score": 0.0},
        ],
    )
    db.execute("COMMIT")
    dataset = db.execute(
        "SELECT dataset_code, version, total_cases, group_name FROM dataset"
    ).fetchone()
    bound = db.execute(
        "SELECT dataset_code, dataset_version, case_total, case_done, status FROM run_dataset"
    ).fetchone()
    row = db.execute(
        "SELECT metric_code, value, ci_lower, ci_upper, sample_size, status_light, judge_calls "
        "FROM run_metric WHERE id = ?", (metric_id,),
    ).fetchone()
    assert dataset == ("QA-D1", "hnu-v1", 44, "retrieval_qa")
    assert bound == ("QA-D1", "hnu-v1", 18, 18, "completed")
    assert row == ("recall_in_domain", 0.6111, 0.3794, 0.8429, 18, "green", 0)
    caliber = json.loads(db.execute("SELECT caliber_json FROM run_metric").fetchone()[0])
    assert caliber["diagnostic_id"] == "RUN-X-r1"
    assert caliber["scopes"][0]["datasets"] == ["QA-D1"]
    assert db.execute("SELECT COUNT(*) FROM case_result").fetchone()[0] == 2
    assert db.execute(
        "SELECT status FROM handoff_metric_projection"
    ).fetchone()[0] == "projected"


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"status": "na", "value": None, "reason": None}, "缺少原因"),
        ({"unit": "ms"}, "不支持的指标单位"),
        ({"sample": None, "value": 0.5}, "有效样本量"),
        ({"value": None}, "缺少点估计"),
    ],
)
def test_unprojectable_metric_leaves_reason(
    db: sqlite3.Connection, tmp_path: Path, overrides: dict, reason: str,
) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    batch = store.metric_batch("BATCH-1")
    assert store.project_metric_result(
        recipe_id=1, round_no=1, batch_run_id=batch, payload=_real_payload(**overrides),
    ) is None
    db.execute("COMMIT")
    status, note = db.execute(
        "SELECT status, reason FROM handoff_metric_projection"
    ).fetchone()
    assert status == "unprojected"
    assert reason in note
    assert db.execute("SELECT COUNT(*) FROM run_metric").fetchone()[0] == 0


def test_na_metric_requires_reason_and_is_projectable(db: sqlite3.Connection, tmp_path: Path) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    batch = store.metric_batch("BATCH-1")
    store.project_metric_result(
        recipe_id=1, round_no=1, batch_run_id=batch,
        payload=_real_payload(
            status="na", value=None, confidence_interval=None,
            reason="无 inject 探针（灰盒限制）",
        ),
    )
    db.execute("COMMIT")
    light, na_reason = db.execute(
        "SELECT status_light, na_reason FROM run_metric"
    ).fetchone()
    assert (light, na_reason) == ("na", "无 inject 探针（灰盒限制）")


def test_projection_without_cases_is_partial(db: sqlite3.Connection, tmp_path: Path) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    batch = store.metric_batch("BATCH-1")
    store.project_metric_result(
        recipe_id=1, round_no=1, batch_run_id=batch, payload=_real_payload(),
    )
    db.execute("COMMIT")
    assert db.execute("SELECT status FROM handoff_metric_projection").fetchone()[0] == "partial"
    assert db.execute("SELECT COUNT(*) FROM run_metric").fetchone()[0] == 1


def test_mock_run_writes_metric_tables_without_case_detail(
    tmp_path: Path,
) -> None:
    db = sqlite3.connect(tmp_path / "run.sqlite")
    try:
        runtime = HandoffEvolutionRuntime(db, tmp_path / "payloads")
        scenario = load_scenario(DEFAULT_SCENARIO)
        metric = AsyncMockMetricRunTool(
            MockMetricTaskService(scenario["metrics"]), sleep=lambda _: None,
        )
        result = runtime.run(scenario, run_id="RUN-STAGE2", metric_tool=metric)
        assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
        assert db.execute("SELECT COUNT(*) FROM dataset").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM run_dataset").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM run_metric").fetchone()[0] == 1
        status, note = db.execute(
            "SELECT status, reason FROM handoff_metric_projection"
        ).fetchone()
        assert status == "partial" and "逐题" in note
    finally:
        db.close()


def test_case_rows_map_and_reject_unknown_status() -> None:
    rows = case_result_rows([
        {"case_id": "c1", "status": "passed", "hit_count": 2, "gold_count": 2, "value": 1.0,
         "question_digest": "sha256:abc"},
    ])
    assert rows == [{
        "case_code": "c1", "result": "pass", "hit_count": 2, "gold_count": 2,
        "score": 1.0, "fail_summary": None, "case_hash_snapshot": "sha256:abc",
    }]
    with pytest.raises(ProjectionGap, match="无法映射"):
        case_result_rows([{"case_id": "c1", "status": "weird"}])


def test_project_metric_accepts_legacy_dataset_version() -> None:
    projection = project_metric({
        "metric_id": "recall_cross_domain", "status": "MEASURABLE", "score": 0.778,
        "sample_count": 236, "dataset_version": "QA-D2@v2.4.0",
    })
    assert (projection.dataset_code, projection.dataset_version) == ("QA-D2", "v2.4.0")
    assert projection.values["value"] == 0.778
    assert projection.values["status_light"] == "trend"


class _RealProbe:
    """真实 Probe 替身：只读、证据定位为受控文件引用。"""

    spec = RETRIEVE_SPEC

    def __init__(self, locator: str) -> None:
        self.locator = locator

    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(
            ok=True, payload={"chunks": [{"id": "doc-1"}]}, summary="真实检索返回 1 条",
            evidence_source=EvidenceSource.PROBE_RAW, evidence_locator=self.locator,
            is_mock=False,
        )


def _action_ctx(store: HandoffRunStore) -> RunContext:
    return RunContext(
        run_id="RUN-REAL", target_id="hnu_grad", trigger_level=TriggerLevel.T2,
        trigger_source="manual", trigger_time=utcnow(), budget=BudgetLedger(),
        is_mock=False, round=1,
    )


def test_real_action_store_accepts_controlled_locator(
    db: sqlite3.Connection, tmp_path: Path,
) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    action_store = HandoffActionStore(
        db, tmp_path / "ev", lambda ctx: ActionScope(store.loop_id, 1, store.probe_batch(1)),
        is_mock=False,
    )
    action_store.create_schema()
    registry = ToolRegistry()
    registry.register(_RealProbe("file:///tmp/evidence/real.json"))
    ctx = _action_ctx(store)
    ctx.recipe = EvalRecipe(
        recipe_id="REC", incident_ref="EVT", intent="intent",
        steps=[RecipeStep(step_id=1, tool="probe.retrieve", params={"query": "q"},
                          purpose="p", expected_evidence="e", stop_condition="s")],
    )
    assert ActionStage(registry, step_observer=action_store).run(ctx).status == "ACTION_OK"
    # 检索类证据不写 evidence（正式表只收 metric/changelog），但必须进 handoff_evidence。
    code, payload_ref, source = db.execute(
        "SELECT evidence_code, payload_ref, source FROM handoff_evidence"
    ).fetchone()
    assert source == "PROBE_RAW"
    assert Path(payload_ref).is_file()
    assert not code.startswith("MOCK-")
    assert db.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone()[0] == 1


def test_real_action_store_rejects_mock_locator(
    db: sqlite3.Connection, tmp_path: Path,
) -> None:
    store = _store(db, tmp_path, is_mock=False, system_code="hnu_grad", adapter_code="hnu-live")
    action_store = HandoffActionStore(
        db, tmp_path / "ev", lambda ctx: ActionScope(store.loop_id, 1, store.probe_batch(1)),
        is_mock=False,
    )
    action_store.create_schema()
    registry = ToolRegistry()
    registry.register(_RealProbe("mock://probe.retrieve/step-1"))
    ctx = _action_ctx(store)
    ctx.recipe = EvalRecipe(
        recipe_id="REC", incident_ref="EVT", intent="intent",
        steps=[RecipeStep(step_id=1, tool="probe.retrieve", params={"query": "q"},
                          purpose="p", expected_evidence="e", stop_condition="s")],
    )
    outcome = ActionStage(registry, step_observer=action_store).run(ctx)
    # Action 阶段先按「真实工具不得使用 mock 定位」判定契约违例，证据不落表。
    assert outcome.status != "ACTION_OK"
    assert action_store.evidence_codes(ctx) == {}


def _metric_tool(handler, **kwargs) -> HttpDiagnosticMetricRunTool:
    client = httpx.Client(base_url="http://localhost/api/v1", transport=httpx.MockTransport(handler))
    return HttpDiagnosticMetricRunTool(
        client,
        adapter_id="hnu-live",
        tested_system="hnu_grad",
        track="PRIVATE",
        level=TriggerLevel.T2,
        metric_catalog=static_catalog(metrics={"recall_in_domain": ("T2",)}),
        sampling={"strategy": "first", "count": 20, "seed": 0},
        is_mock=False,
        **kwargs,
    )


def test_case_rows_follow_next_cursor_and_stop_at_limit() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/metrics/recall_in_domain/cases/list"
        params = dict(request.url.params)
        seen.append(params)
        if "cursor" not in params:
            return httpx.Response(200, json={
                "items": [{"case_id": "c1", "status": "pass"}],
                "has_more": True, "next_cursor": "page-2",
            })
        return httpx.Response(200, json={
            "items": [{"case_id": "c2", "status": "fail"}],
            "has_more": False, "next_cursor": None,
        })

    tool = _metric_tool(handler)
    rows = tool.case_rows({
        "metric_id": "recall_in_domain", "task_id": "task-1", "adapter_id": "hnu-live",
        "tested_system": "hnu_grad",
        "datasets": [{"dataset_id": "QA-D1", "version": "hnu-v1"}],
    })
    assert [row["case_id"] for row in rows] == ["c1", "c2"]
    assert seen[0]["result"] == "all" and seen[0]["dataset_id"] == "QA-D1"
    assert seen[1]["cursor"] == "page-2"


def test_handoff_db_with_replay_goes_live_not_mock(tmp_path: Path) -> None:
    """交接库 + 真实感知输入必须走真实装配；缺服务配置时明确报错，不静默退回 Mock。"""
    from openkb_eval.agent_core.agent_settings import AgentSettings
    from openkb_eval.agent_core.errors import ConfigError
    from openkb_eval.evolve.demo import run_demo

    replay = PerceptionInput(
        target_id="hnu_grad",
        metric_samples=(),
        trigger_type=TriggerType.METRIC_DROP,
        is_mock=False,
    )
    with pytest.raises(ConfigError) as excinfo:
        run_demo(
            handoff_db=tmp_path / "live.sqlite",
            replay_input=replay,
            settings=AgentSettings(),
            trigger_level=TriggerLevel.T2,
        )
    assert excinfo.value.error_code == "LIVE_SERVICE_CONFIG_MISSING"


def test_real_run_requires_explicit_assembly(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "guard.sqlite")
    try:
        runtime = HandoffEvolutionRuntime(db, tmp_path / "payloads")
        with pytest.raises(ValueError, match="真实运行缺少装配项"):
            runtime.run({}, run_id="RUN-GUARD", is_mock=False)
    finally:
        db.close()

