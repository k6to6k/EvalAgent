"""感知-规划联调：事件存储注入、规划按七值分流、感知结果进入运行上下文。

对应 ``docs/evolve/11.9-11.15.md`` §3.2.1 联调施工计划第 1~4 步与 §3.2.2 验收标准：

1. 两个不同 ``run_id`` 命中同一活动业务键 → 同一 ``incident_id``，两个运行都能走完五阶段；
2. 重放同一 ``run_id`` → ``replayed``，不追加观察点；
3. 进程重启（重新打开同一库文件）后仍能读到该事件；
4. 感知业务结果如实进入运行上下文，规划不再把「无事故」当成「缺 Incident」。

分工说明：``SqliteIncidentStore`` 的内部状态机、冲突回滚与合并窗口校验属于 B 的感知实现，
已有独立用例覆盖；本文件只验证 A 的联调链路——是否正确注入、读取、分流与留痕。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from openkb_eval.agent_core.models import (
    ActionReport,
    AgentRunTerminalState,
    Attribution,
    AttributionOutput,
    AttributionStatus,
    EvidenceRef,
    EvidenceSource,
    Executor,
    IncidentStatus,
    PerceptionOutcome,
    PerceptionResult,
    StageName,
    TriggerLevel,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.demo import build_runner, run_demo
from openkb_eval.evolve.incident_store_sqlite import SqliteIncidentStore
from openkb_eval.evolve.llm.mock_client import MockLLMClient
from openkb_eval.evolve.loop import AgentRunResult, EvalAgentRunner
from openkb_eval.evolve.rules import FileRuleRepository, MetricSample
from openkb_eval.evolve.stages.base import Stage, StageOutcome
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import build_mock_registry


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


class _InsufficientAttribution:
    """归因桩：先给一次「证据不足」触发回边，之后正常结束。

    回边条件依赖「本轮证据相比上一轮有更新」：若两轮证据集合完全相同，
    主控会判定找不到更多证据并直接收敛，不会再进入第 2 轮。
    """

    name = StageName.ATTRIBUTING
    executor = Executor.HITL

    def __init__(self) -> None:
        self.calls = 0

    def run(self, ctx: RunContext) -> StageOutcome:
        self.calls += 1
        # 每轮产出一条证据，保证第 1 轮进入第 2 轮时「证据有更新」
        ctx.action_report = ActionReport(
            recipe_id=(ctx.recipe.recipe_id if ctx.recipe else "RCP-PYTEST"),
            steps=[],
            evidence=[EvidenceRef(
                evidence_id=f"EV-R{self.calls}",
                source=EvidenceSource.PROBE_RAW,
                locator=f"mock://pytest/round-{self.calls}",
                supports="测试用例构造的证据",
                produced_by_step=self.calls,
                is_mock=True,
            )],
        )
        if self.calls == 1:
            # A2-3：回边依赖有效结构化补查任务（check_id/target）。
            ctx.attribution_output = AttributionOutput(
                attribution=Attribution(
                    attribution_id="ATTR-R1",
                    incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                    status=AttributionStatus.INSUFFICIENT_EVIDENCE,
                    hypothesis="证据不足，需继续补查",
                    missing_evidence=["缺失命中明细"],
                    needs_further_probe=True,
                    proposed_checks=[
                        '{"check_id": "R1-CHK-01", "target": "复核语料入库时间与索引版本", "expected_evidence": "语料版本与变更记录"}',
                    ],
                )
            )
            # 归因只发「建议回边」信号（signals_replan），是否继续由 Runner 裁决
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message="证据不足",
                signals_replan=True,
            )
        return StageOutcome(stage=self.name, status="ATTRIBUTED", message="证据充分")


class _NoopStage:
    """后置阶段桩：只记录「被执行过」，不产出任何业务结果。"""

    def __init__(self, name: StageName, executor: Executor) -> None:
        self.name = name
        self.executor = executor

    def run(self, ctx: RunContext) -> StageOutcome:
        return StageOutcome(stage=self.name, status="NOOP")


@pytest.fixture
def real_rules_path(rules_path: Path, tmp_path: Path) -> Path:
    """复制示例规则并取消 ``is_example`` 标记：规则内容不变，只是不再是示例规则。

    真实运行会拒绝示例规则，但真实运行的其它检查（持久化、合并、冲突）仍需要被测，
    因此用同样的规则内容、非示例的版本标识来隔离「规则是否为示例」这一维度。
    """
    data = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    data["is_example"] = False
    data["rules_version"] = "0.1-real-check"
    target = tmp_path / "rules_real.yaml"
    target.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return target


def _run_with_store(
    scenario: dict[str, Any], rules_path: Path, db_path: Path, run_id: str,
    *, is_mock: bool = True,
) -> tuple[AgentRunResult, list[str]]:
    """按生产入口的方式运行：每次独立打开同一库文件，跑完即关闭（等价于进程重启）。"""
    store = SqliteIncidentStore(db_path)
    try:
        runner, _ = build_runner(
            scenario, rules_path=rules_path, run_id=run_id, incident_store=store,
            is_mock=is_mock, metric_is_mock=False,
        )
        result = runner.run(
            run_id=run_id,
            target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
            trigger_source="pytest",
        )
        incident = result.context.incident
        return result, list(store.run_ids(incident.incident_id)) if incident else []
    finally:
        store.close()


def _stage_status(result: AgentRunResult) -> dict[str, str]:
    """阶段自身状态（``result.log.stages`` 记录的是终态口径，端口不符，故取阶段输出）。"""
    return {outcome.stage.value: outcome.status for outcome in result.stage_outcomes}


def _sample(values: tuple[float, ...], samples: tuple[int, ...]) -> MetricSample:
    return MetricSample(
        metric_id="recall_cross_domain",
        dataset_version="QA-D2@v2.4.0",
        periods=("2026-W40", "2026-W41", "2026-W42"),
        values=values,
        sample_sizes=samples,
    )


def _perception_planning_runner(
    scenario: dict[str, Any],
    rules_path: Path,
    perception_input: PerceptionInput,
    *,
    is_mock: bool = True,
) -> EvalAgentRunner:
    """装配真实感知 + 规划，后三阶段用不执行任何动作的桩，便于隔离规划入口行为。"""
    registry, _ = build_mock_registry(scenario)
    stages: list[Stage] = [
        PerceptionStage(FileRuleRepository(rules_path).load_active(), perception_input),
        PlanningStage(
            MockLLMClient({}),  # 未预置任何输出：一旦发起规划请求就会失败，用来证明「没有调用」
            registry,
            PlanningInput(
                available_tools=tuple(spec.name for spec in registry.list_specs()),
                capability_summary={},
            ),
        ),
        _NoopStage(StageName.ACTING, Executor.DETERMINISTIC),
        _NoopStage(StageName.ATTRIBUTING, Executor.HITL),
        _NoopStage(StageName.EVOLVING, Executor.HITL),
    ]
    return EvalAgentRunner(stages, llm_call_limit=10, rules_version="test", is_mock=is_mock)


# ---------------------------------------------------------------------------
# 1. 事件跨运行合并 / 重放 / 重启可读 / 状态流转
# ---------------------------------------------------------------------------


def test_two_runs_with_same_business_key_share_incident(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    db = tmp_path / "incidents.db"
    first, observed_first = _run_with_store(scenario, rules_path, db, "RUN-INT-A")
    second, observed_second = _run_with_store(scenario, rules_path, db, "RUN-INT-B")

    assert first.context.incident is not None and second.context.incident is not None
    assert first.context.incident.incident_id == second.context.incident.incident_id
    assert observed_first == ["RUN-INT-A"]
    assert observed_second == ["RUN-INT-A", "RUN-INT-B"]
    # 合并后第二个运行仍能出计划：计划引用的就是历史事件标识
    assert second.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert second.context.recipe is not None
    assert second.context.recipe.incident_ref == second.context.incident.incident_id


def test_replaying_same_run_id_does_not_append_observation(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    db = tmp_path / "incidents.db"
    first, _ = _run_with_store(scenario, rules_path, db, "RUN-INT-A")
    _run_with_store(scenario, rules_path, db, "RUN-INT-B")
    replay, observed_replay = _run_with_store(scenario, rules_path, db, "RUN-INT-A")

    assert first.context.incident is not None and replay.context.incident is not None
    assert replay.context.incident.incident_id == first.context.incident.incident_id
    assert observed_replay == ["RUN-INT-A", "RUN-INT-B"]
    resolution = next(
        outcome.extra["incident_resolution"]
        for outcome in replay.stage_outcomes
        if outcome.extra.get("incident_resolution")
    )
    assert resolution == "replayed"


def test_incident_survives_process_restart(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    db = tmp_path / "incidents.db"
    first, _ = _run_with_store(scenario, rules_path, db, "RUN-INT-A")
    incident_id = first.context.incident.incident_id if first.context.incident else ""

    reopened = SqliteIncidentStore(db)  # 独立连接，等价于进程重启后查询
    try:
        stored = reopened.get(incident_id)
        assert stored is not None
        assert stored.incident_id == incident_id
        assert reopened.run_ids(incident_id) == ("RUN-INT-A",)
    finally:
        reopened.close()


def test_closed_incident_releases_key_and_new_run_creates_new_incident(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    db = tmp_path / "incidents.db"
    first, _ = _run_with_store(scenario, rules_path, db, "RUN-INT-A")
    incident_id = first.context.incident.incident_id if first.context.incident else ""

    store = SqliteIncidentStore(db)
    try:
        store.transition(incident_id, IncidentStatus.ASSIGNED, actor="pytest")
        store.transition(incident_id, IncidentStatus.CLOSED, actor="pytest", reason="已修复")
        assert [event.to_status for event in store.status_history(incident_id)] == [
            IncidentStatus.ASSIGNED,
            IncidentStatus.CLOSED,
        ]
    finally:
        store.close()

    again, observed = _run_with_store(scenario, rules_path, db, "RUN-INT-C")
    assert again.context.incident is not None
    assert again.context.incident.incident_id != incident_id
    assert observed == ["RUN-INT-C"]


def test_run_demo_with_incident_db_reuses_existing_incident(
    rules_path: Path, tmp_path: Path,
) -> None:
    db = tmp_path / "demo.db"
    first = run_demo(rules_path=rules_path, run_id="RUN-DEMO-1", incident_db=db, mock=True)
    second = run_demo(rules_path=rules_path, run_id="RUN-DEMO-2", incident_db=db, mock=True)

    assert first.context.incident is not None and second.context.incident is not None
    assert first.context.incident.incident_id == second.context.incident.incident_id
    assert second.log.terminal_state is AgentRunTerminalState.COMPLETED


def test_run_demo_without_incident_db_keeps_run_scoped_incident(
    rules_path: Path, tmp_path: Path,
) -> None:
    """不传库路径时不持久化：事件只存在于本次运行，且不会有重放语义。"""
    result = run_demo(rules_path=rules_path, run_id="RUN-DEMO-0", mock=True)
    assert result.context.incident is not None
    assert result.context.incident.incident_id == "INC-RUN-DEMO-0"
    assert _stage_status(result)["PERCEIVING"] == "INCIDENT"
    assert not (tmp_path / "data").exists()


# ---------------------------------------------------------------------------
# 2. 规划按七值分流
# ---------------------------------------------------------------------------


def test_no_incident_skips_planning_without_llm_call(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    """未触发建单：规划跳过而不报失败，且不消耗 LLM 调用。"""
    perception_input = PerceptionInput(
        target_id=str(scenario["target_id"]),
        metric_samples=(_sample((0.862, 0.858, 0.842), (240, 238, 236)),),
        trigger_type="metric_drop",
    )
    result = _perception_planning_runner(scenario, rules_path, perception_input).run(
        run_id="RUN-INT-CALM", target_id=str(scenario["target_id"])
    )

    assert result.context.perception is not None
    assert result.context.perception.outcome is PerceptionOutcome.NO_INCIDENT
    assert result.context.recipe is None
    assert result.context.budget.llm_calls == 0
    # 无事故由感知自身收尾（不进入后续阶段），终态与阶段状态都要如实为「无事故」
    assert result.log.terminal_state is AgentRunTerminalState.NO_INCIDENT
    assert _stage_status(result) == {"PERCEIVING": "NO_INCIDENT"}


def test_rule_config_error_aborts_before_planning(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    """真实运行使用示例规则属于规则配置错误：规划入口拦截并报出具体原因。"""
    perception_input = PerceptionInput(
        target_id=str(scenario["target_id"]),
        metric_samples=(_sample((0.862, 0.841, 0.778), (240, 238, 236)),),
        trigger_type="metric_drop",
        is_mock=True,
    )
    runner = _perception_planning_runner(scenario, rules_path, perception_input, is_mock=False)
    result = runner.run(run_id="RUN-INT-BAD", target_id=str(scenario["target_id"]))

    perception = result.context.perception
    assert perception is not None
    assert perception.outcome is PerceptionOutcome.RULE_CONFIG_ERROR
    # 感知已明确报错收尾：不发起任何规划请求，错误类别与原因都要留在上下文里
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED
    assert result.context.budget.llm_calls == 0
    assert _stage_status(result)["PERCEIVING"] == PerceptionOutcome.RULE_CONFIG_ERROR.value
    note = next(n for n in result.context.notes if n.get("error_code") == "RULE_CONFIG_ERROR")
    assert "模拟指标或示例劣化规则" in note["message"]


def test_insufficient_sample_aborts_before_planning(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    perception_input = PerceptionInput(
        target_id=str(scenario["target_id"]),
        metric_samples=(_sample((0.95, 0.90, 0.70), (240, 238, 12)),),
        trigger_type="metric_drop",
    )
    result = _perception_planning_runner(scenario, rules_path, perception_input).run(
        run_id="RUN-INT-FEW", target_id=str(scenario["target_id"])
    )

    assert result.context.perception is not None
    assert result.context.perception.outcome is PerceptionOutcome.INSUFFICIENT_SAMPLE
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED
    assert _stage_status(result)["PERCEIVING"] == PerceptionOutcome.INSUFFICIENT_SAMPLE.value
    assert result.context.budget.llm_calls == 0


def test_incident_outcome_enters_planning(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    """七值 INCIDENT 才放行；计划实际引用的是感知交接的事件。"""
    runner, _ = build_runner(
        scenario, rules_path=rules_path, run_id="RUN-INT-OK", incident_store=SqliteIncidentStore(":memory:")
    )
    result = runner.run(run_id="RUN-INT-OK", target_id=str(scenario["target_id"]))

    assert result.context.perception is not None
    assert result.context.perception.outcome is PerceptionOutcome.INCIDENT
    assert result.context.recipe is not None
    assert result.context.incident is not None
    assert result.context.recipe.incident_ref == result.context.incident.incident_id
    assert _stage_status(result)["PLANNING"] == "PLAN_OK"


@pytest.mark.parametrize(
    ("outcome", "terminal_state", "expected_status"),
    [
        (PerceptionOutcome.NO_INCIDENT, None, "SKIPPED_BY_PERCEPTION"),
        (PerceptionOutcome.NO_INCIDENT, AgentRunTerminalState.ABORTED, "ABORTED"),
        (PerceptionOutcome.RESULT_NOT_READY, None, "ABORTED"),
        (PerceptionOutcome.COMPARISON_INVALID, None, "ABORTED"),
        (PerceptionOutcome.INPUT_INVALID, None, "ABORTED"),
        (PerceptionOutcome.RULE_CONFIG_ERROR, None, "ABORTED"),
        (PerceptionOutcome.INSUFFICIENT_SAMPLE, None, "ABORTED"),
    ],
)
def test_planning_entry_branches_by_outcome(
    outcome: PerceptionOutcome, terminal_state: AgentRunTerminalState | None, expected_status: str,
) -> None:
    """逐值覆盖规划入口：只有 INCIDENT 生成计划，其余按原因收敛。"""
    stage = PlanningStage(
        MockLLMClient({}), ToolRegistry(),
        PlanningInput(available_tools=(), capability_summary={}),
    )
    ctx = RunContext(
        run_id="RUN-UNIT-ENTRY", target_id="SYS-MOCK-001", trigger_level=TriggerLevel.T2,
        trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
        terminal_state=terminal_state,
    )
    ctx.perception = PerceptionResult(outcome=outcome, reason=f"{outcome.value} 原因")

    result = stage.run(ctx)
    assert result.status == expected_status
    assert outcome.value in result.message
    assert ctx.budget.llm_calls == 0


def test_planning_without_perception_keeps_legacy_abort() -> None:
    """未接感知阶段直接调规划：沿用「缺 Incident 即 ABORTED」，不误判为无事故。"""
    stage = PlanningStage(
        MockLLMClient({}), ToolRegistry(),
        PlanningInput(available_tools=(), capability_summary={}),
    )
    ctx = RunContext(
        run_id="RUN-UNIT-NOPER", target_id="SYS-MOCK-001", trigger_level=TriggerLevel.T2,
        trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
    )
    result = stage.run(ctx)
    assert result.status == "ABORTED"
    assert result.terminal_state is AgentRunTerminalState.ABORTED


# ---------------------------------------------------------------------------
# 3. 感知结果进入运行上下文
# ---------------------------------------------------------------------------


def test_run_context_carries_perception_result(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id="RUN-INT-LOG")
    result = runner.run(run_id="RUN-INT-LOG", target_id=str(scenario["target_id"]))

    perception = result.context.perception
    assert perception is not None
    assert perception.outcome is PerceptionOutcome.INCIDENT
    assert result.context.incident is not None
    assert perception.incident is not None
    assert perception.incident.incident_id == result.context.incident.incident_id
    # 阶段记录中的感知输出与上下文对象同源
    assert result.stage_outcomes[0].extra["perception"]["outcome"] == perception.outcome.value


def test_perception_stage_records_rules_and_inputs(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id="RUN-INT-TRACE")
    result = runner.run(run_id="RUN-INT-TRACE", target_id=str(scenario["target_id"]))
    extra = result.stage_outcomes[0].extra

    assert extra["rules_version"] == result.log.rules_version.split("(")[0]
    assert extra["input_is_mock"] is True
    assert [item["metric_id"] for item in extra["metric_inputs"]] == ["recall_cross_domain"]
    # 未注入存储：事件只存在于本轮运行，如实记为「未持久化」，不伪造已落盘
    assert extra["incident_persisted"] is False
    assert "incident_resolution" not in extra


def test_perception_cost_is_zero(scenario: dict[str, Any], rules_path: Path) -> None:
    """AG-06：感知是确定性阶段，LLM 与 Probe 调用恒为 0。"""
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id="RUN-INT-COST")
    result = runner.run(run_id="RUN-INT-COST", target_id=str(scenario["target_id"]))
    perceiving = result.log.stages[0]
    assert perceiving.llm_calls == 0
    assert perceiving.probe_calls == 0


def test_not_ready_series_lands_in_result_not_ready(rules_path: Path) -> None:
    """上游未就绪的序列走 RESULT_NOT_READY，并保留来源状态，不伪装成无事故。"""
    perception_input = PerceptionInput(
        target_id="SYS-MOCK-001",
        metric_samples=(
            MetricSample(
                metric_id="recall_cross_domain",
                dataset_version="QA-D2@v2.4.0",
                periods=("2026-W40", "2026-W41", "2026-W42"),
                values=(0.862, 0.841, 0.778),
                sample_sizes=(240, 238, 236),
                result_statuses=("MEASURABLE", "MEASURABLE", "NOT_READY"),
            ),
        ),
        trigger_type="metric_drop",
    )
    stage = PerceptionStage(FileRuleRepository(rules_path).load_active(), perception_input)
    outcome = stage.run(
        RunContext(
            run_id="RUN-INT-NOTREADY", target_id="SYS-MOCK-001", trigger_level=TriggerLevel.T2,
            trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
        )
    )
    assert outcome.status == PerceptionOutcome.RESULT_NOT_READY.value
    assert outcome.extra["perception"]["detail"]["result_status"] == "PENDING"


# ---------------------------------------------------------------------------
# 4. A5：持久化失败走 REJECTED 阶段状态（B 交接 §2.2）
# ---------------------------------------------------------------------------


def test_real_hit_without_durable_store_is_rejected(
    scenario: dict[str, Any], rules_path: Path, real_rules_path: Path,
) -> None:
    """真实运行命中但无 durable 存储：阶段 REJECTED、终态 ABORTED、不交付事件。

    依据 B 交接 §2.2：「真实命中缺少 durable 存储时抛
    ``IncidentPersistenceError(error_code="INCIDENT_STORE_MISSING")``；当前 Runner 对这类
    ``OpenKBError`` 走 ``REJECTED`` 阶段状态及 ``ABORTED`` 终态路径」。
    """
    runner, _ = build_runner(
        scenario, rules_path=real_rules_path, run_id="RUN-INT-NODB",
        is_mock=False, metric_is_mock=False,
    )
    result = runner.run(run_id="RUN-INT-NODB", target_id=str(scenario["target_id"]))

    perceiving = result.stage_outcomes[0]
    assert perceiving.status == "REJECTED"
    assert perceiving.terminal_state is AgentRunTerminalState.ABORTED
    assert (result.error or {}).get("error_code") == "INCIDENT_STORE_MISSING"
    # 持久化拒绝不得交付事件，规划也不得用伪造事件启动
    assert result.context.incident is None
    assert result.context.perception is None
    assert result.context.recipe is None
    assert result.context.budget.llm_calls == 0
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED


def test_memory_store_is_not_durable_for_real_run(
    scenario: dict[str, Any], real_rules_path: Path,
) -> None:
    """``:memory:`` 存储不满足真实运行的 durable 要求，同样拒绝。"""
    store = SqliteIncidentStore(":memory:")
    try:
        assert store.durable is False
        runner, _ = build_runner(
            scenario, rules_path=real_rules_path, run_id="RUN-INT-MEM", incident_store=store,
            is_mock=False, metric_is_mock=False,
        )
        result = runner.run(run_id="RUN-INT-MEM", target_id=str(scenario["target_id"]))
    finally:
        store.close()

    assert result.stage_outcomes[0].status == "REJECTED"
    assert (result.error or {}).get("error_code") == "INCIDENT_STORE_MISSING"
    assert result.context.incident is None
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED


def test_example_rules_are_rejected_in_real_run(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    """示例规则在真实运行中属于规则配置错误，不进入持久化环节。"""
    runner, _ = build_runner(
        scenario, rules_path=rules_path, run_id="RUN-INT-EX", incident_store=SqliteIncidentStore(":memory:"),
        is_mock=False,
    )
    result = runner.run(run_id="RUN-INT-EX", target_id=str(scenario["target_id"]))

    assert result.stage_outcomes[0].status == PerceptionOutcome.RULE_CONFIG_ERROR.value
    assert result.context.incident is None
    assert result.context.budget.llm_calls == 0


# ---------------------------------------------------------------------------
# 5. A4：N_A / FAILED / UNCERTAIN 来源状态（B 交接 §2.2、§4-4）
# ---------------------------------------------------------------------------


def _point_status_outcome(rules_path: Path, status: str) -> Any:
    perception_input = PerceptionInput(
        target_id="SYS-MOCK-001",
        metric_samples=(
            MetricSample(
                metric_id="recall_cross_domain",
                dataset_version="QA-D2@v2.4.0",
                periods=("2026-W40", "2026-W41", "2026-W42"),
                values=(0.862, 0.841, 0.778),
                sample_sizes=(240, 238, 236),
                result_statuses=("MEASURABLE", "MEASURABLE", status),
                # N_A / FAILED / UNCERTAIN 按 MetricSample.validate 约定必须带原因
                status_reasons=(None, None, f"{status} 来源说明"),
            ),
        ),
        trigger_type="metric_drop",
    )
    stage = PerceptionStage(FileRuleRepository(rules_path).load_active(), perception_input)
    return stage.run(
        RunContext(
            run_id=f"RUN-INT-{status}", target_id="SYS-MOCK-001", trigger_level=TriggerLevel.T2,
            trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
        )
    )


@pytest.mark.parametrize(
    ("source_status", "handoff_status"),
    [("NOT_READY", "PENDING"), ("N_A", "N_A"), ("FAILED", "FAILED")],
)
def test_source_status_maps_to_handoff_status(
    rules_path: Path, source_status: str, handoff_status: str,
) -> None:
    """未就绪 / N/A / 失败按固定对应关系写入三值交接状态。"""
    outcome = _point_status_outcome(rules_path, source_status)
    detail = outcome.extra["perception"]["detail"]

    assert outcome.status == PerceptionOutcome.RESULT_NOT_READY.value
    assert detail["result_status"] == handoff_status
    assert detail["source_status"] == source_status
    issues = [i for i in detail["metric_issues"] if i["period"] == "2026-W42"]
    assert [i["result_status"] for i in issues] == [handoff_status]


def test_uncertain_keeps_source_status_without_handoff_value(rules_path: Path) -> None:
    """``UNCERTAIN`` 保留在 source_status，不虚构三值交接状态（B 交接 §2.2）。"""
    outcome = _point_status_outcome(rules_path, "UNCERTAIN")
    detail = outcome.extra["perception"]["detail"]

    assert outcome.status == PerceptionOutcome.RESULT_NOT_READY.value
    assert detail["source_status"] == "UNCERTAIN"
    assert "result_status" not in detail
    issues = [i for i in detail["metric_issues"] if i["period"] == "2026-W42"]
    assert "result_status" not in issues[0]
    assert issues[0]["source_status"] == "UNCERTAIN"


# ---------------------------------------------------------------------------
# 6. A1：冲突回滚不脏写（B 交接 §3-2、§4-4 第 5 个场景）
# ---------------------------------------------------------------------------


def test_conflicting_known_value_rolls_back_without_dirty_write(
    scenario: dict[str, Any], real_rules_path: Path, tmp_path: Path,
) -> None:
    """同周期已知值不同 → INCIDENT_MERGE_CONFLICT；库内事件与观察记录都不被污染。"""
    db = tmp_path / "incidents.db"
    first, _ = _run_with_store(scenario, real_rules_path, db, "RUN-INT-A", is_mock=False)
    incident_id = first.context.incident.incident_id if first.context.incident else ""
    assert incident_id
    first_values = [p.value for p in first.context.incident.metric_window[0].points]  # type: ignore[union-attr]

    # 同一业务键，但 W42 的值被改写 → 来源冲突
    conflicting = copy.deepcopy(scenario)
    conflicting["metric_samples"][0]["points"][-1]["value"] = 0.5

    store = SqliteIncidentStore(db)
    try:
        runner, _ = build_runner(
            conflicting, rules_path=real_rules_path, run_id="RUN-INT-X", incident_store=store,
            is_mock=False, metric_is_mock=False,
        )
        result = runner.run(run_id="RUN-INT-X", target_id=str(conflicting["target_id"]))
        observed = list(store.run_ids(incident_id))
        stored = store.get(incident_id)
    finally:
        store.close()

    # 本轮被拒：阶段 REJECTED、终态 ABORTED、不交付事件
    assert result.stage_outcomes[0].status == "REJECTED"
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED
    assert (result.error or {}).get("error_code") == "INCIDENT_MERGE_CONFLICT"
    assert result.context.incident is None
    assert result.context.budget.llm_calls == 0

    # 不脏写：事件仍是首次值，冲突 run 未登记为观察
    assert observed == ["RUN-INT-A"]
    assert stored is not None
    assert [p.value for p in stored.metric_window[0].points] == first_values


# ---------------------------------------------------------------------------
# 7. A2：运行记录持久化感知细节（B 交接 §4-3、§1 B-10）
# ---------------------------------------------------------------------------


def test_persisted_run_log_carries_perception_result(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    """回读**已落盘**的运行记录即可解释一次「未就绪 / 不可比 / 持久化拒绝」。

    依据 B 交接 §4-3：「为运行记录选择并实现持久化位置，保存感知
    ``outcome/detail/reason``、``metric_issues``、规则结果…」。
    """
    from openkb_eval.agent_core.persistence import SqliteRunLogStore

    db = tmp_path / "runlog.db"
    store = SqliteRunLogStore(db)
    try:
        runner, _ = build_runner(
            scenario, rules_path=rules_path, run_id="RUN-INT-LOG1", store=store
        )
        runner.run(run_id="RUN-INT-LOG1", target_id=str(scenario["target_id"]))
    finally:
        store.close()

    # 独立连接回读，等价于事后审计
    reopened = SqliteRunLogStore(db)
    try:
        log = reopened.get("RUN-INT-LOG1")
    finally:
        reopened.close()

    assert log is not None
    assert log.perception is not None
    assert log.perception.outcome is PerceptionOutcome.INCIDENT
    assert log.perception.reason
    assert log.perception.incident is not None
    assert log.perception.incident.incident_id == "INC-RUN-INT-LOG1"
    assert log.perception.rule_results


def test_persisted_run_log_explains_not_ready(rules_path: Path, tmp_path: Path) -> None:
    """未就绪运行的落盘记录必须能说明「为什么没就绪」，而不只是一个终态。"""
    from openkb_eval.agent_core.persistence import SqliteRunLogStore

    perception_input = PerceptionInput(
        target_id="SYS-MOCK-001",
        metric_samples=(
            MetricSample(
                metric_id="recall_cross_domain",
                dataset_version="QA-D2@v2.4.0",
                periods=("2026-W40", "2026-W41", "2026-W42"),
                values=(0.862, 0.841, 0.778),
                sample_sizes=(240, 238, 236),
                result_statuses=("MEASURABLE", "MEASURABLE", "N_A"),
                status_reasons=(None, None, "该周期 N/A：语料重建中"),
            ),
        ),
        trigger_type="metric_drop",
    )
    registry, _ = build_mock_registry({})
    stages: list[Stage] = [
        PerceptionStage(FileRuleRepository(rules_path).load_active(), perception_input),
        PlanningStage(
            MockLLMClient({}), registry,
            PlanningInput(available_tools=(), capability_summary={}),
        ),
        _NoopStage(StageName.ACTING, Executor.DETERMINISTIC),
        _NoopStage(StageName.ATTRIBUTING, Executor.HITL),
        _NoopStage(StageName.EVOLVING, Executor.HITL),
    ]
    db = tmp_path / "runlog-na.db"
    store = SqliteRunLogStore(db)
    try:
        runner = EvalAgentRunner(stages, store=store, llm_call_limit=10, rules_version="test")
        runner.run(run_id="RUN-INT-NA", target_id="SYS-MOCK-001")
    finally:
        store.close()

    reopened = SqliteRunLogStore(db)
    try:
        log = reopened.get("RUN-INT-NA")
    finally:
        reopened.close()

    assert log is not None and log.perception is not None
    assert log.perception.outcome is PerceptionOutcome.RESULT_NOT_READY
    assert log.perception.detail["result_status"] == "N_A"
    assert "语料重建中" in log.perception.reason
    assert log.perception.detail["metric_issues"]


def test_run_log_without_perception_stays_none() -> None:
    """没经过感知的运行（历史 / 独立规划调用）回读后为 ``None``，不伪造感知结果。"""
    from openkb_eval.agent_core.models import AgentRunLog
    from openkb_eval.evolve.runlog import build_run_log

    ctx = RunContext(
        run_id="RUN-INT-NOPER", target_id="SYS-MOCK-001", trigger_level=TriggerLevel.T2,
        trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
    )
    log = build_run_log(
        ctx, [], terminal_state=AgentRunTerminalState.ABORTED,
        completed_scope="", rules_version="test",
    )
    assert log.perception is None
    # 旧记录（无该字段）必须仍可解析：向后兼容
    payload = log.model_dump(mode="json")
    payload.pop("perception")
    assert AgentRunLog.model_validate(payload).perception is None


# ---------------------------------------------------------------------------
# 8. A3：Incident 已提交而运行记录缺失的对账（B 交接 §4-4、OPEN-04）
# ---------------------------------------------------------------------------


class _FailingRunLogStore:
    """模拟「事件已提交、运行记录写失败」的存储。"""

    def save(self, log: Any) -> None:
        raise OSError("磁盘写入失败（模拟）")

    def get(self, run_id: str) -> Any:
        return None

    def list_run_ids(self) -> list[str]:
        return []


def test_reconciler_reports_run_with_committed_incident_but_no_log(
    scenario: dict[str, Any], real_rules_path: Path, tmp_path: Path,
) -> None:
    """事件已入库、运行记录写失败 → 对账输出该 run，事件本身不被回滚或改写。"""
    from openkb_eval.evolve.runlog import IncidentRunLogReconciler

    db = tmp_path / "incidents.db"
    store = SqliteIncidentStore(db)
    failing = _FailingRunLogStore()
    try:
        runner, _ = build_runner(
            scenario, rules_path=real_rules_path, run_id="RUN-INT-ORPHAN",
            incident_store=store, is_mock=False, metric_is_mock=False, store=failing,
        )
        with pytest.raises(OSError):
            runner.run(run_id="RUN-INT-ORPHAN", target_id=str(scenario["target_id"]))

        # 事件已提交：这是真实业务事实，不因审计写入失败而回滚
        incident = store.get("INC-RUN-INT-ORPHAN")
        assert incident is not None
        assert store.run_ids("INC-RUN-INT-ORPHAN") == ("RUN-INT-ORPHAN",)

        missing = IncidentRunLogReconciler(store, failing).reconcile("INC-RUN-INT-ORPHAN")
    finally:
        store.close()

    assert [item.run_id for item in missing] == ["RUN-INT-ORPHAN"]
    assert missing[0].incident_id == "INC-RUN-INT-ORPHAN"
    assert missing[0].current_status == "open"


def test_reconciler_returns_empty_when_all_runs_logged(
    scenario: dict[str, Any], real_rules_path: Path, tmp_path: Path,
) -> None:
    from openkb_eval.agent_core.persistence import SqliteRunLogStore
    from openkb_eval.evolve.runlog import IncidentRunLogReconciler

    store = SqliteIncidentStore(tmp_path / "incidents.db")
    logs = SqliteRunLogStore(tmp_path / "runlog.db")
    try:
        runner, _ = build_runner(
            scenario, rules_path=real_rules_path, run_id="RUN-INT-OKLOG",
            incident_store=store, is_mock=False, metric_is_mock=False, store=logs,
        )
        runner.run(run_id="RUN-INT-OKLOG", target_id=str(scenario["target_id"]))
        missing = IncidentRunLogReconciler(store, logs).reconcile("INC-RUN-INT-OKLOG")
    finally:
        store.close()
        logs.close()

    assert missing == []


def test_reconciler_rejects_unknown_incident(tmp_path: Path) -> None:
    from openkb_eval.agent_core.persistence import InMemoryRunLogStore
    from openkb_eval.evolve.runlog import IncidentRunLogReconciler

    store = SqliteIncidentStore(tmp_path / "x.db")
    try:
        with pytest.raises(ValueError, match="不存在"):
            IncidentRunLogReconciler(store, InMemoryRunLogStore()).reconcile("INC-NOT-EXIST")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. B3：多轮循环下感知结果不被覆盖（先固化当前行为）
# ---------------------------------------------------------------------------


def _multi_round_scenario(scenario: dict[str, Any], *, calm_after_first: bool) -> dict[str, Any]:
    """制造「第 1 轮证据不足 → 第 2 轮」的多轮场景。

    ``calm_after_first`` 为真时把第 1 轮感知之后的指标改成不再劣化，用于验证
    「第 2 轮重新感知发现已恢复」。
    """
    multi = copy.deepcopy(scenario)
    attr = multi["attribution"]["attribution"]
    attr["status"] = "INSUFFICIENT_EVIDENCE"
    attr["evidence_chain"] = []
    attr["needs_further_probe"] = True
    attr["proposed_checks"] = [
        {"target": "核查语料与索引变更", "expected_evidence": "语料版本与变更记录"},
    ]
    multi["attribution"]["change_proposals"] = []
    return multi


def test_perception_runs_every_round(scenario: dict[str, Any], rules_path: Path) -> None:
    """多轮诊断每轮重新感知，四阶段在每一轮都出现（DECIDED-06）。"""
    multi = _multi_round_scenario(scenario, calm_after_first=False)
    runner, _ = build_runner(
        multi, rules_path=rules_path, run_id="RUN-INT-MULTI", max_rounds=2, llm_call_limit=20
    )
    result = runner.run(run_id="RUN-INT-MULTI", target_id=str(scenario["target_id"]))

    per_stage: dict[str, set[int]] = {}
    for rec in result.log.stages:
        per_stage.setdefault(rec.stage.value, set()).add(rec.round)
    for name in ("PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING"):
        assert per_stage[name] == {1, 2}
    assert result.context.perception is not None
    assert result.context.perception.outcome is PerceptionOutcome.INCIDENT


def test_perception_key_is_round_scoped(
    scenario: dict[str, Any], rules_path: Path, tmp_path: Path,
) -> None:
    """轮次感知键独立：同一 run_id 的两轮不会被事件存储判成重放。"""
    multi = _multi_round_scenario(scenario, calm_after_first=False)
    db = tmp_path / "incidents.db"
    store = SqliteIncidentStore(db)
    try:
        runner, _ = build_runner(
            multi, rules_path=rules_path, run_id="RUN-INT-KEY", max_rounds=2,
            llm_call_limit=20, incident_store=store, metric_is_mock=False,
        )
        result = runner.run(run_id="RUN-INT-KEY", target_id=str(scenario["target_id"]))
        incident = result.context.incident
        observed = list(store.run_ids(incident.incident_id)) if incident else []
    finally:
        store.close()

    assert observed == ["RUN-INT-KEY::r1", "RUN-INT-KEY::r2"]
    resolutions = [
        o.extra.get("incident_resolution") for o in result.stage_outcomes
        if o.extra.get("incident_resolution")
    ]
    assert resolutions == ["created", "merged"]


def test_second_round_no_incident_converges(
    scenario: dict[str, Any], rules_path: Path,
) -> None:
    """第 2 轮感知为 NO_INCIDENT（指标已恢复）→ 收敛 NO_INCIDENT，不进入规划。"""
    from openkb_eval.evolve.mock_replay import MockPlanningClient

    multi = _multi_round_scenario(scenario, calm_after_first=True)
    registry, _ = build_mock_registry(multi)

    ruleset = FileRuleRepository(rules_path).load_active()
    first = PerceptionInput(
        target_id=str(multi["target_id"]),
        metric_samples=(
            MetricSample(
                metric_id="recall_cross_domain", dataset_version="QA-D2@v2.4.0",
                periods=("2026-W40", "2026-W41", "2026-W42"),
                values=(0.862, 0.841, 0.778), sample_sizes=(240, 238, 236),
            ),
        ),
        trigger_type="metric_drop",
    )
    calm = PerceptionInput(
        target_id=str(multi["target_id"]),
        metric_samples=(
            MetricSample(
                metric_id="recall_cross_domain", dataset_version="QA-D2@v2.4.0",
                periods=("2026-W40", "2026-W41", "2026-W42"),
                values=(0.862, 0.858, 0.842), sample_sizes=(240, 238, 236),
            ),
        ),
        trigger_type="metric_drop",
    )
    calls = {"n": 0}

    class _SwitchingPerception(PerceptionStage):
        """第 1 轮用劣化数据，第 2 轮用已恢复数据。"""

        def run(self, ctx: RunContext) -> StageOutcome:
            calls["n"] += 1
            # ``PerceptionStage.run(ctx)`` 只读 ``self.data``；每轮先切换到本轮输入
            # （真实运行由 Metric 每轮重新读数，这里用两份预置输入模拟切换）。
            self.data = first if calls["n"] == 1 else calm
            return super().run(ctx)

    stages: list[Stage] = [
        _SwitchingPerception(ruleset, first),
        PlanningStage(
            MockPlanningClient(multi, run_id="RUN-INT-RECOVER"), registry,
            PlanningInput(available_tools=tuple(s.name for s in registry.list_specs()),
                          capability_summary={}),
        ),
        _NoopStage(StageName.ACTING, Executor.DETERMINISTIC),
        # 第 1 轮归因给出「证据不足」以触发第 2 轮
        _InsufficientAttribution(),
        _NoopStage(StageName.EVOLVING, Executor.HITL),
    ]
    # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
    from openkb_eval.evolve.demo import _mock_catalog_snapshot

    runner = EvalAgentRunner(
        stages,
        llm_call_limit=20,
        rules_version="test",
        max_rounds=2,
        catalog_snapshot=_mock_catalog_snapshot(multi, run_id="RUN-INT-RECOVER"),
    )
    result = runner.run(run_id="RUN-INT-RECOVER", target_id=str(multi["target_id"]))

    assert calls["n"] == 2
    assert result.log.terminal_state is AgentRunTerminalState.NO_INCIDENT
    assert result.context.perception is not None
    assert result.context.perception.outcome is PerceptionOutcome.NO_INCIDENT


# ---------------------------------------------------------------------------
# 10. B1：Metric 能力目录前置断言（真实接口未到，先把契约锁住）
# ---------------------------------------------------------------------------


def test_metric_catalog_protocol_accepts_static_impl() -> None:
    """B 的真实 Metric 目录只要实现两个方法即可被校验器直接使用。"""
    from openkb_eval.evolve.catalog import MetricCatalog, static_catalog

    catalog = static_catalog(metrics={"recall_cross_domain": ("T2", "T3")})
    assert isinstance(catalog, MetricCatalog)
    assert catalog.is_available("recall_cross_domain") is True
    assert catalog.is_available("M1-99") is False
    assert catalog.trigger_levels_of("recall_cross_domain") == frozenset({"T2", "T3"})
    assert catalog.trigger_levels_of("M1-99") == frozenset()


def test_unavailable_catalog_is_conservative() -> None:
    """真实目录未就绪时的保守默认：一律「不可用」，不得瞎放行。"""
    from openkb_eval.evolve.catalog import UnavailableCatalog

    catalog = UnavailableCatalog()
    assert catalog.is_available("recall_cross_domain") is False
    assert catalog.trigger_levels_of("recall_cross_domain") == frozenset()
