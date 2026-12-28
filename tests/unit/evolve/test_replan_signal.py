"""归因「回边信号」语义：归因只给信号，停不停由 Runner 裁决。

本文件锁住三条边界，防止将来又把「判断」和「调度」塞回同一个 terminal_state 字段：

1. 归因证据不足时**不设置 terminal_state**，只设 ``signals_replan``；
2. 单轮路径下该信号让运行收敛为 ``INSUFFICIENT_EVIDENCE``，而不是被进化阶段
   误报成 ``ABORTED``（缺少归因产物）；
3. 归因得出充分结论时，信号为 False，运行照常进入进化阶段。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    AttributionStatus,
    Executor,
    Incident,
    IncidentStatus,
    StageName,
    StepStatus,
    ActionReport,
    StepResult,
    TriggerType,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.demo import (
    DEFAULT_RULES,
    DEFAULT_SCENARIO,
    _mock_catalog_snapshot,
    build_runner,
)
from openkb_eval.evolve.stages.attribution import AttributionStage
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.stages.evolution import EvolutionStage
from openkb_eval.evolve.stages.perception import PerceptionStage
from openkb_eval.evolve.stages.planning import PlanningStage
from openkb_eval.evolve.loop import EvalAgentRunner
from openkb_eval.evolve.demo import _render_mock_outputs, _to_samples
from openkb_eval.evolve.llm.mock_client import MockLLMClient
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.stages.action import ActionStage
from openkb_eval.evolve.stages.attribution import AttributionInput
from openkb_eval.evolve.stages.planning import PlanningInput
from openkb_eval.evolve.tools.mock_tools import build_mock_registry
from openkb_eval.evolve.validator import parse_attribution_output


def _load_scenario() -> dict[str, Any]:
    return yaml.safe_load(Path(DEFAULT_SCENARIO).read_text(encoding="utf-8"))


def _scenario(kind: str) -> dict[str, Any]:
    """kind: insufficient | rejected | sufficient"""
    scenario = copy.deepcopy(_load_scenario())
    attr = scenario["attribution"]["attribution"]
    if kind == "insufficient":
        attr["status"] = "INSUFFICIENT_EVIDENCE"
        attr["root_cause_class"] = None
        attr["needs_further_probe"] = True
        attr["proposed_checks"] = [
            {"target": "复核语料入库时间与索引版本", "expected_evidence": "语料版本与变更记录"},
        ]
        scenario["attribution"]["change_proposals"] = []
    elif kind == "rejected":
        attr["evidence_chain"][0]["evidence_id"] = "EV-99"  # 不存在的证据 → 校验失败
    return scenario


def _scenario_target_state(scenario: dict[str, Any]) -> dict[str, Any] | None:
    """Mock 场景的真实检索配置状态：从 change_proposals 的 retrieval_config before 提取。"""
    for p in (scenario.get("attribution") or {}).get("change_proposals") or []:
        if p.get("proposal_type") == "retrieval_config":
            before = (p.get("change_content") or {}).get("before") or {}
            if before:
                return dict(before)
    return None


def _run(scenario: dict[str, Any], *, run_id: str) -> Any:
    runner, _ = build_runner(
        scenario, rules_path=DEFAULT_RULES, run_id=run_id, llm_call_limit=10
    )
    return runner.run(
        run_id=run_id, target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_source="pytest",
    )


# ---------------------------------------------------------------------------
# 1. 归因阶段自身的返回形态
# ---------------------------------------------------------------------------


def _attribution_outcome(scenario: dict[str, Any], rules_path: Path, run_id: str) -> StageOutcome:
    """只跑到归因阶段，直接观察它的 StageOutcome。"""
    from openkb_eval.evolve.stages.perception import PerceptionInput

    client = MockLLMClient(_render_mock_outputs(run_id, scenario))
    registry, _ = build_mock_registry(scenario)
    ruleset = FileRuleRepository(rules_path).load_active()
    target_state = _scenario_target_state(scenario)
    stages = [
        PerceptionStage(
            ruleset,
            PerceptionInput(
                target_id=str(scenario["target_id"]),
                metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
                trigger_type=TriggerType.METRIC_DROP,
            ),
        ),
        PlanningStage(
            client, registry,
            PlanningInput(
                available_tools=tuple(s.name for s in registry.list_specs()),
                capability_summary={},
            ),
        ),
        ActionStage(registry),
        AttributionStage(client, AttributionInput(target_state=target_state)),
        EvolutionStage(target_state=target_state),
    ]
    runner = EvalAgentRunner(
        stages,
        llm_call_limit=10,
        rules_version="test",
        # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id=run_id),
    )
    result = runner.run(run_id=run_id, target_id=str(scenario["target_id"]))
    return next(o for o in result.stage_outcomes if o.stage is StageName.ATTRIBUTING)


def test_insufficient_attribution_sets_signal_not_terminal(rules_path: Path) -> None:
    outcome = _attribution_outcome(_scenario("insufficient"), rules_path, "RUN-SIG-1")
    assert outcome.status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value
    assert outcome.signals_replan is True
    assert outcome.terminal_state is None, "归因不得直接给终态，须由 Runner 裁决"
    assert outcome.should_stop is False


def test_rejected_attribution_sets_signal_not_terminal(rules_path: Path) -> None:
    """校验失败（伪造证据）同样只是「本轮无结论」，不越权定终态。"""
    outcome = _attribution_outcome(_scenario("rejected"), rules_path, "RUN-SIG-2")
    assert outcome.signals_replan is True
    assert outcome.terminal_state is None


def test_sufficient_attribution_sets_no_signal(rules_path: Path) -> None:
    outcome = _attribution_outcome(_scenario("sufficient"), rules_path, "RUN-SIG-3")
    assert outcome.signals_replan is False
    assert outcome.should_stop is False


# ---------------------------------------------------------------------------
# 2. Runner 端的裁决
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["insufficient", "rejected"])
def test_runner_converges_to_insufficient_without_entering_evolution(kind: str) -> None:
    """单轮：无结论时收敛为 INSUFFICIENT_EVIDENCE，且不因缺少归因产物误报 ABORTED。"""
    result = _run(_scenario(kind), run_id=f"RUN-SIG-{kind}")
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert "EVOLVING" not in [r.stage.value for r in result.log.stages]


def test_sufficient_run_still_reaches_evolution() -> None:
    result = _run(_scenario("sufficient"), run_id="RUN-SIG-OK")
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert [r.stage.value for r in result.log.stages][-1] == "EVOLVING"


def test_insufficient_run_records_skip_note() -> None:
    """跳过的原因必须留痕，否则事后无法区分「没结论」与「进化阶段坏了」。"""
    result = _run(_scenario("insufficient"), run_id="RUN-SIG-NOTE")
    notes = [n for n in result.context.notes if n.get("skipped_evolution")]
    assert notes, f"缺少跳过进化的说明，notes={result.context.notes}"


def test_multi_round_signals_drive_loop() -> None:
    """多轮：signals_replan 才是回边判据，terminal_state 不再参与。"""
    from openkb_eval.evolve.mock_replay import MockPlanningClient

    class _SwitchPerception(PerceptionStage):
        def __init__(self, ruleset, first, calm) -> None:
            super().__init__(ruleset, first)
            self._first, self._calm, self._n = first, calm, 0

        def run(self, ctx):  # type: ignore[override]
            self._n += 1
            self.data = self._first if self._n == 1 else self._calm
            return super().run(ctx)

    class _InsufficientAttribution:
        name = StageName.ATTRIBUTING
        executor = Executor.HITL

        def __init__(self) -> None:
            self.calls = 0

        def run(self, ctx: RunContext) -> StageOutcome:
            from openkb_eval.agent_core.models import EvidenceRef, EvidenceSource

            self.calls += 1
            # 每轮产出一条证据：**ID 固定为 EV-01**，只有内容（summary）随轮变化。
            # 这正是真实场景：下一轮跑同样的步骤，编号不变、返回内容变了。
            # 回边要求「证据内容有更新」，按 ID 比对会在这里误判。
            ctx.action_report = ActionReport(
                recipe_id=(ctx.recipe.recipe_id if ctx.recipe else "RCP-PYTEST"),
                steps=[],
                evidence=[
                    EvidenceRef(
                        evidence_id="EV-01",
                        source=EvidenceSource.PROBE_RAW,
                        locator="mock://pytest/retrieve-1",
                        supports="测试用例构造的证据",
                        produced_by_step=1,
                        summary=f"第 {self.calls} 轮检索结果",
                        is_mock=True,
                    )
                ],
            )
            if self.calls == 1:
                # A2-3：回边依赖有效结构化补查任务（check_id/target）。
                from openkb_eval.agent_core.models import (
                    Attribution, AttributionOutput, AttributionStatus,
                )
                ctx.attribution_output = AttributionOutput(
                    attribution=Attribution(
                        attribution_id="ATTR-R1",
                        incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                        status=AttributionStatus.INSUFFICIENT_EVIDENCE,
                        hypothesis="证据不足",
                        needs_further_probe=True,
                        proposed_checks=[
                            '{"check_id": "R1-CHK-01", "target": "复核语料入库时间与索引版本", "expected_evidence": "语料版本与变更记录"}',
                        ],
                    )
                )
                return StageOutcome(
                    stage=self.name,
                    status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                    message="证据不足",
                    signals_replan=True,
                )
            return StageOutcome(stage=self.name, status="ATTRIBUTED", message="证据充分")

    scenario = _load_scenario()
    registry, _ = build_mock_registry(scenario)
    ruleset = FileRuleRepository(Path(DEFAULT_RULES)).load_active()

    from openkb_eval.evolve.stages.perception import PerceptionInput

    first = PerceptionInput(
        target_id=str(scenario["target_id"]),
        metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
        trigger_type=TriggerType.METRIC_DROP,
    )
    attribution = _InsufficientAttribution()
    runner = EvalAgentRunner(
        [
            _SwitchPerception(ruleset, first, first),
            PlanningStage(
                MockPlanningClient(scenario, run_id="RUN-MR-SIG"), registry,
                PlanningInput(
                    available_tools=tuple(s.name for s in registry.list_specs()),
                    capability_summary={},
                ),
            ),
            ActionStage(registry),
            attribution,
            EvolutionStage(),
        ],
        llm_call_limit=20,
        rules_version="test",
        max_rounds=2,
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id="RUN-MR-SIG"),
    )
    result = runner.run(run_id="RUN-MR-SIG", target_id=str(scenario["target_id"]))

    assert attribution.calls == 2, "回边信号应驱动第 2 轮"
    assert [r.round for r in result.context.history] == [1, 2]
    assert result.context.history[0].need_replan is True
    assert result.context.history[-1].need_replan is False
    # ID 集合两轮相同，只有内容指纹不同——证明回边依据的是内容而非编号
    assert (
        result.context.history[0].evidence_ids
        == result.context.history[1].evidence_ids
        == ("EV-01",)
    )
    assert result.context.history[0].evidence_digest != result.context.history[1].evidence_digest


# ---------------------------------------------------------------------------
# 3. 静态约束：归因不得再直接给终态
# ---------------------------------------------------------------------------


def test_attribution_never_signals_stop_via_terminal_state() -> None:
    """行为约束：归因返回的 StageOutcome 永不设置 terminal_state。

    唯一例外是「缺少行动结果或 Incident」这种前置条件不满足，属于阶段无法启动，
    不是对诊断结论的裁决；它由 ``test_precondition_aborts`` 单独锁定。
    """
    for kind in ("insufficient", "rejected", "sufficient"):
        outcome = _attribution_outcome(_scenario(kind), Path(DEFAULT_RULES), f"RUN-NT-{kind}")
        assert outcome.terminal_state is None, (
            f"{kind}: 归因不应指定运行终态，终态由 Runner 统一裁决"
        )


# ---------------------------------------------------------------------------
# 4. 完整收敛链路：第 1 轮不足 → 第 2 轮补到证据 → 归因充分 → 进入进化阶段
# ---------------------------------------------------------------------------


def test_round2_sufficiency_converges_and_enters_evolution() -> None:
    """完整闭环：第 1 轮判证据不足并提补查项，第 2 轮按补查方向取证后判充分。

    这条链路此前只有前半段（不足 → 有更新 → 继续），收敛段没有用例。
    """
    from openkb_eval.agent_core.models import (
        ActionReport,
        ApprovalMode,
        Attribution,
        AttributionOutput,
        ChangeContent,
        ChangeProposal,
        EvalRecipe,
        EvidenceChainEntry,
        EvidenceRef,
        EvidenceSource,
        ProposalStatus,
        ProposalType,
        RecipeStep,
        RiskLevel,
        RootCauseClass,
    )

    class _TwoRoundAttribution:
        """第 1 轮：证据不足 + 补查项；第 2 轮：证据充分 + 1 张提案。"""

        name = StageName.ATTRIBUTING
        executor = Executor.LLM

        def __init__(self) -> None:
            self.calls = 0

        def run(self, ctx: RunContext) -> StageOutcome:
            self.calls += 1
            # 每轮产出一条证据，内容随轮变化（指纹不同）
            evidence = EvidenceRef(
                evidence_id="EV-01",
                source=EvidenceSource.PROBE_RAW,
                locator="mock://probe.retrieve/step-1",
                supports="跨域检索命中数下降" if self.calls == 1 else "检索命中已恢复正常",
                produced_by_step=1,
                summary=f"第 {self.calls} 轮检索结果",
                is_mock=True,
            )
            ctx.action_report = ActionReport(
                recipe_id=(ctx.recipe.recipe_id if ctx.recipe else "RCP-T"),
                steps=[],
                evidence=[evidence],
            )

            if self.calls == 1:
                ctx.attribution_output = AttributionOutput(
                    attribution=Attribution(
                        attribution_id="ATTR-R1",
                        incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                        status=AttributionStatus.INSUFFICIENT_EVIDENCE,
                        hypothesis="初步判断偏向检索侧，但缺少命中明细",
                        missing_evidence=["跨域查询的命中明细"],
                        needs_further_probe=True,
                        proposed_checks=[
                            json.dumps({
                                "check_id": "R1-CHK-01",
                                "target": "用 probe.retrieve 拉取跨域查询的召回结果",
                                "expected_evidence": "跨域查询的命中明细",
                            }, ensure_ascii=False),
                        ],
                    )
                )
                return StageOutcome(
                    stage=self.name,
                    status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                    message="证据不足",
                    signals_replan=True,
                )

            ctx.attribution_output = AttributionOutput(
                attribution=Attribution(
                    attribution_id="ATTR-R2",
                    incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                    status=AttributionStatus.SUFFICIENT_EVIDENCE,
                    root_cause_class=RootCauseClass.RETRIEVAL,
                    hypothesis="补充检索明细后确认是检索侧问题",
                    evidence_chain=[
                        EvidenceChainEntry(
                            evidence_id="EV-01",
                            source=EvidenceSource.PROBE_RAW,
                            locator="mock://probe.retrieve/step-1",
                            supports="检索命中已恢复正常",
                        )
                    ],
                ),
                change_proposals=[
                    ChangeProposal(
                        proposal_id="PROP-R2",
                        incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                        attribution_ref="ATTR-R2",
                        proposal_type=ProposalType.RETRIEVAL_CONFIG,
                        target_component="SYS-MOCK-001.retrieval",
                        change_content=ChangeContent(before={"retrieve_top_k": 5}, after={"retrieve_top_k": 10}),
                        rationale="命中下降，扩大召回范围",
                        evidence_chain=["EV-01"],
                        expected_gain="召回回到基线",
                        verification_recipe="同版本连续两周期复测",
                        rollback_plan="回退 retrieve_top_k=5",
                        risk_level=RiskLevel.MEDIUM,
                        approval_mode=ApprovalMode.MANUAL,
                        status=ProposalStatus.PENDING,
                    )
                ],
            )
            return StageOutcome(stage=self.name, status="ATTRIBUTED", message="证据充分")

    class _BecauseChecksPlan:
        """第 2 轮的计划必须沿上一轮补查项的方向取证（用 probe.retrieve）。"""

        name = StageName.PLANNING
        executor = Executor.LLM

        def __init__(self) -> None:
            self.calls = 0

        def run(self, ctx: RunContext) -> StageOutcome:
            self.calls += 1
            ctx.recipe = EvalRecipe(
                recipe_id=f"RCP-{self.calls}",
                incident_ref=(ctx.incident.incident_id if ctx.incident else "INC-T"),
                intent="按补查方向取证" if self.calls > 1 else "初次取证",
                steps=[
                    RecipeStep(
                        step_id=1, tool="probe.retrieve", params={},
                        purpose="检索取证", expected_evidence="召回结果",
                        stop_condition="拿到结果",
                    )
                ],
            )
            return StageOutcome(stage=self.name, status="PLAN_OK", message="ok")

    class _NoopActing:
        name = StageName.ACTING
        executor = Executor.DETERMINISTIC

        def run(self, ctx: RunContext) -> StageOutcome:
            return StageOutcome(stage=self.name, status="ACTION_OK")

    scenario = _load_scenario()
    ruleset = FileRuleRepository(Path(DEFAULT_RULES)).load_active()
    from openkb_eval.evolve.stages.perception import PerceptionInput

    perception_input = PerceptionInput(
        target_id=str(scenario["target_id"]),
        metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
        trigger_type=TriggerType.METRIC_DROP,
    )
    attribution = _TwoRoundAttribution()
    runner = EvalAgentRunner(
        [
            PerceptionStage(ruleset, perception_input),
            _BecauseChecksPlan(),
            _NoopActing(),
            attribution,
            EvolutionStage(target_state={"retrieve_top_k": 5}),
        ],
        llm_call_limit=20,
        rules_version="test",
        max_rounds=2,
    )
    result = runner.run(run_id="RUN-CONVERGE", target_id=str(scenario["target_id"]))

    # 第 2 轮判充分 → 跳出循环 → 进进化阶段 → 终态 COMPLETED
    assert attribution.calls == 2
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    stages = [r.stage.value for r in result.log.stages]
    assert "EVOLVING" in stages, f"证据充分后应进入进化阶段，实际阶段链={stages}"
    assert result.context.history[0].need_replan is True
    assert result.context.history[0].proposed_checks, "第 1 轮必须记录补查项"
    assert result.context.history[-1].need_replan is False
    assert result.context.queued_proposals, "充分且有提案时应进入待审批队列"
