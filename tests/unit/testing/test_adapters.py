"""测试适配器（``openkb_eval.testing``）行为用例。

覆盖三类约定：
1. 正常结果：``MockAdapter`` 返回 ``ok=True`` 的 ``ToolOutput``，并记录调用参数；
2. 工具失败：``FaultyAdapter(mode="raise")`` 抛 ``ToolCallFailed``，``ok_false`` 返回失败但可读；
3. 契约违规：``FaultyAdapter(mode="bad_type")`` 返回非 ``ToolOutput``。

第三部分再把这些适配器放进真实执行链（``ActionStage`` / ``EvalAgentRunner``），
确认「失败不会被记成成功、也不生成证据」——这是 v3.0 §4.4 的硬要求。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    StepStatus,
    ToolLayer,
    TriggerType,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.agent_core.tool_result import CONTRACT_VIOLATION, ProbeErrorCode, ToolOutput
from openkb_eval.evolve.demo import _mock_catalog_snapshot, _render_mock_outputs, _to_samples
from openkb_eval.evolve.llm.mock_client import MockLLMClient
from openkb_eval.evolve.loop import EvalAgentRunner
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.stages.action import ActionStage
from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
from openkb_eval.evolve.stages.evolution import EvolutionStage
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.agent_core.testing_adapters import FaultyAdapter, MockAdapter

TOOL_NAMES = ("probe.audit", "metric.run", "probe.retrieve")


# ---------------------------------------------------------------------------
# 1. 正常结果
# ---------------------------------------------------------------------------


def test_package_imports_adapters() -> None:
    """测试替身入口（别克整合目录：``openkb_eval.agent_core.testing_adapters``）可导入。"""
    import openkb_eval.agent_core.testing_adapters as testing_pkg

    assert hasattr(testing_pkg, "MockAdapter")
    assert hasattr(testing_pkg, "FaultyAdapter")


def test_mock_adapter_returns_ok_output() -> None:
    adapter = MockAdapter("probe.audit", payload={"chunks": 3})
    output = adapter.invoke({"scopes": ["changelog"]})

    assert isinstance(output, ToolOutput)
    assert output.ok is True
    assert output.payload == {"chunks": 3}
    assert output.is_mock is True
    assert output.error_code is None
    assert adapter.calls == [{"scopes": ["changelog"]}]


def test_mock_adapter_exposes_tool_spec() -> None:
    adapter = MockAdapter("metric.run", layer=ToolLayer.METRIC)
    assert adapter.spec.name == "metric.run"
    assert adapter.spec.layer is ToolLayer.METRIC
    assert adapter.spec.side_effects.value == "READ_ONLY"


# ---------------------------------------------------------------------------
# 2. 工具失败
# ---------------------------------------------------------------------------


def test_faulty_adapter_raise_mode() -> None:
    adapter = FaultyAdapter("probe.audit", mode="raise", error_code=ProbeErrorCode.TIMEOUT)
    with pytest.raises(ToolCallFailed) as excinfo:
        adapter.invoke({})

    assert excinfo.value.error_code == str(ProbeErrorCode.TIMEOUT)
    assert excinfo.value.probe == "probe.audit"
    assert excinfo.value.detail["is_mock"] is True
    assert adapter.expected_step_status is StepStatus.FAILED


def test_faulty_adapter_ok_false_mode_keeps_error() -> None:
    adapter = FaultyAdapter(
        "probe.retrieve", mode="ok_false", error_code=ProbeErrorCode.RETRIEVAL_FAILED
    )
    output = adapter.invoke({"query": "x"})

    assert output.ok is False
    assert output.error_code == ProbeErrorCode.RETRIEVAL_FAILED
    assert output.error_message


# ---------------------------------------------------------------------------
# 3. 契约违规
# ---------------------------------------------------------------------------


def test_faulty_adapter_bad_type_returns_non_tool_output() -> None:
    adapter = FaultyAdapter("probe.audit", mode="bad_type")
    output: Any = adapter.invoke({})
    assert not isinstance(output, ToolOutput)


def test_faulty_adapter_rejects_unknown_mode() -> None:
    adapter = FaultyAdapter("probe.audit")
    adapter.mode = "not-a-mode"  # type: ignore[assignment]
    with pytest.raises(AssertionError):
        adapter.invoke({})


# ---------------------------------------------------------------------------
# 4. 放进真实执行链：失败不伪造成功、不生成证据
# ---------------------------------------------------------------------------


def _run_with_adapters(
    factory: type[MockAdapter] | type[FaultyAdapter],
    rules_path: Path,
    run_id: str,
    **kwargs: Any,
) -> Any:
    """把三个工具位替换为同一类测试适配器，跑完整五阶段。"""
    scenario = yaml.safe_load(
        (
            Path(__file__).resolve().parents[3] / "fixtures" / "scenario_cross_domain_recall.yaml"
        ).read_text(encoding="utf-8")
    )
    registry = ToolRegistry()
    for name in TOOL_NAMES:
        registry.register(factory(name, **kwargs))
    llm = MockLLMClient(_render_mock_outputs(run_id, scenario))
    runner = EvalAgentRunner(
        [
            PerceptionStage(
                FileRuleRepository(rules_path).load_active(),
                PerceptionInput(
                    target_id=str(scenario["target_id"]),
                    metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
                    trigger_type=TriggerType.METRIC_DROP,
                ),
            ),
            PlanningStage(
                llm,
                registry,
                PlanningInput(
                    available_tools=tuple(spec.name for spec in registry.list_specs()),
                    capability_summary={},
                ),
            ),
            ActionStage(registry),
            AttributionStage(llm, AttributionInput()),
            EvolutionStage(),
        ],
        llm_call_limit=10,
        rules_version="testing-adapter",
        # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id=run_id),
    )
    return runner.run(run_id=run_id, target_id=str(scenario["target_id"]))


def _steps(result: Any) -> list[Any]:
    report = result.context.action_report
    assert report is not None
    return list(report.steps)


def test_mock_adapter_in_pipeline_records_ok_and_evidence(rules_path: Path) -> None:
    result = _run_with_adapters(MockAdapter, rules_path, "RUN-ADP-OK")

    steps = _steps(result)
    assert steps
    assert all(step.status is StepStatus.OK for step in steps)
    assert all(step.error_code is None for step in steps)
    assert len(result.context.evidence) == len(steps)


@pytest.mark.parametrize("mode", ["raise", "ok_false"])
def test_faulty_adapter_failure_is_not_success(rules_path: Path, mode: str) -> None:
    result = _run_with_adapters(FaultyAdapter, rules_path, f"RUN-ADP-{mode}", mode=mode)

    steps = _steps(result)
    assert steps
    assert all(step.status is not StepStatus.OK for step in steps)
    assert all(step.error_code for step in steps)
    assert result.context.evidence == []
    # 全部步骤失败 → 终态必须是 EXEC_FAILED，而不是 COMPLETED
    assert result.log.terminal_state is AgentRunTerminalState.EXEC_FAILED


def test_faulty_adapter_bad_type_marks_contract_violation(rules_path: Path) -> None:
    result = _run_with_adapters(FaultyAdapter, rules_path, "RUN-ADP-BADTYPE", mode="bad_type")

    steps = _steps(result)
    assert steps
    assert all(step.status is StepStatus.FAILED for step in steps)
    assert {step.error_code for step in steps} == {CONTRACT_VIOLATION}
    assert result.context.evidence == []


def test_faulty_adapter_ok_mode_matches_mock_adapter(rules_path: Path) -> None:
    """``FaultyAdapter(mode="ok")`` 用作对照组：成功路径与 MockAdapter 一致。"""
    result = _run_with_adapters(FaultyAdapter, rules_path, "RUN-ADP-CTRL", mode="ok")
    steps = _steps(result)
    assert steps and all(step.status is StepStatus.OK for step in steps)
