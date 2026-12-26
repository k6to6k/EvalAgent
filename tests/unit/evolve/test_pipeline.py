"""五阶段闭环端到端测试（本轮验收主依据）。

验收要求（用户本轮 §四）逐条对应：
    1. 统一入口启动模拟运行，依次经过五阶段            -> test_demo_runs_all_five_stages
    2. 阶段产物关联同一轮运行，关键输出结构完整        -> test_stage_outputs_link_to_same_run
    3. 正常工具调用成功，未知工具与非法参数被拒绝      -> test_unknown_tool_rejected /
                                                          test_invalid_params_rejected
    4. 工具失败保留错误信息，不伪造成功                -> test_tool_failure_keeps_error
    5. 归因引用的证据真实存在于本轮产物中              -> test_attribution_evidence_exists
    6. 提案停留在待审批状态，未执行真实变更            -> test_proposal_stays_pending
    7. 真实模型调用 0 次，不写入正式结果               -> test_no_real_llm_and_mock_boundary
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    AttributionStatus,
    ProposalStatus,
    StepStatus,
    ToolLayer,
    ToolSideEffect,
    ToolSpec,
    TriggerLevel,
    TriggerType,
)
from openkb_eval.agent_core.tool_result import CONTRACT_VIOLATION, ProbeErrorCode, ToolOutput
from openkb_eval.evolve.demo import _mock_catalog_snapshot, build_runner, run_demo
from openkb_eval.evolve.loop import AgentRunResult, EvalAgentRunner
from openkb_eval.evolve.rules import FileRuleRepository
from openkb_eval.evolve.stages.base import Stage
from openkb_eval.evolve.stages.evolution import EvolutionStage


def _run(scenario: dict[str, Any], rules_path: Path, run_id: str = "RUN-T-0001") -> AgentRunResult:
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id=run_id, llm_call_limit=10)
    return runner.run(
        run_id=run_id,
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_source="pytest",
    )


# ---------------------------------------------------------------------------
# 1. 五阶段按序执行
# ---------------------------------------------------------------------------


def test_demo_runs_all_five_stages(scenario: dict[str, Any], rules_path: Path) -> None:
    result = _run(scenario, rules_path)
    stages = [record.stage.value for record in result.log.stages]
    assert stages == ["PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING", "EVOLVING"]
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED


def test_demo_entry_point_is_runnable() -> None:
    """``run_demo()`` 是本轮要求的统一启动入口。"""
    result = run_demo(run_id="RUN-T-DEMO", mock=True)
    assert result.log.run_id == "RUN-T-DEMO"
    assert len(result.log.stages) == 5


# ---------------------------------------------------------------------------
# 2. 阶段产物关联同一轮运行
# ---------------------------------------------------------------------------


def test_stage_outputs_link_to_same_run(scenario: dict[str, Any], rules_path: Path) -> None:
    result = _run(scenario, rules_path, run_id="RUN-T-LINK")
    ctx = result.context
    assert ctx.incident is not None
    assert ctx.recipe is not None
    assert ctx.action_report is not None
    assert ctx.attribution_output is not None

    assert ctx.incident.incident_id.endswith("RUN-T-LINK")
    assert ctx.recipe.incident_ref == ctx.incident.incident_id
    assert ctx.attribution_output.attribution.incident_ref == ctx.incident.incident_id
    for proposal in ctx.attribution_output.change_proposals:
        assert proposal.incident_ref == ctx.incident.incident_id

    # 运行日志每个阶段都有输入 / 输出引用与耗时
    # 感知阶段的输入就是触发信息本身（trigger:pytest），因此同样不得为空
    assert result.log.stages[0].input_ref == "trigger:pytest"
    for record in result.log.stages:
        assert record.input_ref, f"{record.stage.value} 缺少 input_ref"
        assert record.output_ref
        assert record.ended_at >= record.started_at


def test_incident_carries_rule_version(scenario: dict[str, Any], rules_path: Path) -> None:
    """§2.4.1：命中必须保留规则 ID 与版本。"""
    result = _run(scenario, rules_path)
    assert result.context.incident is not None
    assert result.context.incident.rule_refs == ["EX-001@0.1"]
    assert result.log.rules_version.startswith("0.1-example")


def test_perception_makes_no_llm_or_probe_calls(scenario: dict[str, Any], rules_path: Path) -> None:
    """AG-06：感知阶段 LLM 与 Probe 调用量均为 0。"""
    result = _run(scenario, rules_path)
    perception = result.log.stages[0]
    assert perception.stage.value == "PERCEIVING"
    assert perception.llm_calls == 0
    assert perception.probe_calls == 0


# ---------------------------------------------------------------------------
# 3. 未知工具与非法参数被拒绝（执行前）
# ---------------------------------------------------------------------------


def test_unknown_tool_rejected_before_execution(scenario: dict[str, Any], rules_path: Path) -> None:
    broken = copy.deepcopy(scenario)
    broken["plan"]["steps"][0]["tool"] = "probe.teleport"
    result = _run(broken, rules_path)
    # A1/11-P01：未知工具被拒绝后降级为确定性默认只读取证，不含 teleport
    planning = result.log.stages[1]
    assert planning.status == "PLAN_OK"
    ctx = result.context
    assert ctx.recipe is not None
    # 非法原计划未执行：默认计划是只读 audit，不含 teleport
    assert all(s.tool != "probe.teleport" for s in ctx.recipe.steps)
    assert all(s.tool == "probe.audit" for s in ctx.recipe.steps)
    # 默认计划进入 ActionStage 并实际执行取证
    assert "ACTING" in [r.stage.value for r in result.log.stages]
    assert ctx.action_report is not None and len(ctx.action_report.evidence) > 0
    # 证据不足不伪造归因/提案：终态 INSUFFICIENT_EVIDENCE，不产出可进化提案
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert ctx.attribution_output is None or len(ctx.attribution_output.change_proposals) == 0
    # A1-F2：日志持久化回读——运行日志 notes 含默认策略稳定事件编码
    codes = [n.error_code for n in result.log.notes if n.error_code]
    assert "DEFAULT_PLAN_USED" in codes
    assert "DEFAULT_PLAN_PROBE_INPUT_MISSING" in codes


def test_invalid_params_rejected_before_execution(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    broken = copy.deepcopy(scenario)
    broken["plan"]["steps"][2]["params"] = {"query": "q", "k": 999}
    result = _run(broken, rules_path)
    planning = result.log.stages[1]
    assert planning.status == "PLAN_OK"
    assert result.context.recipe is not None
    assert all(s.params.get("k") != 999 for s in result.context.recipe.steps)


def test_inject_plan_is_rejected(scenario: dict[str, Any], rules_path: Path) -> None:
    """R-8 / D-02：未授权的注入类步骤不得进入执行阶段。"""
    broken = copy.deepcopy(scenario)
    broken["plan"]["steps"][0]["tool"] = "probe.inject"
    broken["plan"]["steps"][0]["params"] = {"docs": []}
    result = _run(broken, rules_path)
    # A1/11-P01：注入被硬拒绝，降级为默认只读取证，不含 inject
    planning = result.log.stages[1]
    assert planning.status == "PLAN_OK"
    assert result.context.recipe is not None
    assert all(s.tool != "probe.inject" for s in result.context.recipe.steps)


# ---------------------------------------------------------------------------
# 4. 工具失败保留错误、不伪造成功
# ---------------------------------------------------------------------------


def test_tool_failure_keeps_error(scenario: dict[str, Any], rules_path: Path) -> None:
    """把 audit 换成故障注入工具：失败必须留痕，成功步骤不受影响。"""
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.demo import _render_mock_outputs, _to_samples
    from openkb_eval.evolve.llm.mock_client import MockLLMClient
    from openkb_eval.evolve.stages.action import ActionStage
    from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
    from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
    from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
    from openkb_eval.evolve.tools.mock_tools import (
        FaultyProbeAuditTool,
        MockMetricRunTool,
        MockRetrieveTool,
    )

    run_id = "RUN-T-FAIL"
    ruleset = FileRuleRepository(rules_path).load_active()

    registry = ToolRegistry()
    registry.register(FaultyProbeAuditTool())
    registry.register(MockMetricRunTool(scenario["metrics"]))
    registry.register(MockRetrieveTool(scenario["retrieve"]))

    client = MockLLMClient(_render_mock_outputs(run_id, scenario))
    stages: list[Stage] = [
        PerceptionStage(
            ruleset,
            PerceptionInput(
                target_id=scenario["target_id"],
                metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
                trigger_type=TriggerType.METRIC_DROP,
            ),
        ),
        PlanningStage(
            client,
            registry,
            PlanningInput(
                available_tools=tuple(s.name for s in registry.list_specs()),
                capability_summary={},
            ),
        ),
        ActionStage(registry),
        AttributionStage(client, AttributionInput()),
        EvolutionStage(),
    ]
    # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
    runner = EvalAgentRunner(
        stages,
        llm_call_limit=10,
        rules_version="test",
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id=run_id),
    )
    result = runner.run(run_id=run_id, target_id=scenario["target_id"])

    assert result.context.action_report is not None
    audit_step = result.context.action_report.steps[0]
    assert audit_step.tool == "probe.audit"
    assert audit_step.status is StepStatus.FAILED
    assert audit_step.error_code == "1001"
    assert "超时" in (audit_step.error_message or "")
    # 未伪造成功：失败步骤没有产出证据
    assert audit_step.evidence_refs == []
    # 其它步骤仍可继续，且证据保留
    assert len(result.context.evidence) == 2


# ---------------------------------------------------------------------------
# 5. 证据回指
# ---------------------------------------------------------------------------


def test_attribution_evidence_exists(scenario: dict[str, Any], rules_path: Path) -> None:
    result = _run(scenario, rules_path)
    ctx = result.context
    assert ctx.action_report is not None
    assert ctx.attribution_output is not None

    available = ctx.evidence_ids()
    assert available  # 本轮确实产出了证据

    attribution = ctx.attribution_output.attribution
    for entry in attribution.evidence_chain:
        assert entry.evidence_id in available
    for proposal in ctx.attribution_output.change_proposals:
        for evidence_id in proposal.evidence_chain:
            assert evidence_id in available


def test_fabricated_evidence_is_rejected(scenario: dict[str, Any], rules_path: Path) -> None:
    """§5.5.1：引用不存在的 evidence_id 必须被拒绝，且不产生提案。"""
    broken = copy.deepcopy(scenario)
    broken["attribution"]["attribution"]["evidence_chain"][0]["evidence_id"] = "EV-99"
    result = _run(broken, rules_path)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE


def test_insufficient_evidence_ends_without_proposal(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    broken = copy.deepcopy(scenario)
    attr = broken["attribution"]["attribution"]
    attr["status"] = "INSUFFICIENT_EVIDENCE"
    attr["root_cause_class"] = None
    attr["needs_further_probe"] = True
    attr["proposed_checks"] = ["按文档入库时间分桶统计召回差异"]
    broken["attribution"]["change_proposals"] = []

    result = _run(broken, rules_path)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert result.context.attribution_output is not None
    assert result.context.attribution_output.attribution.status is (
        AttributionStatus.INSUFFICIENT_EVIDENCE
    )


# ---------------------------------------------------------------------------
# 6. 提案停在待审批
# ---------------------------------------------------------------------------


def test_proposal_stays_pending(scenario: dict[str, Any], rules_path: Path) -> None:
    result = _run(scenario, rules_path)
    ctx = result.context
    assert ctx.attribution_output is not None
    proposals = ctx.attribution_output.change_proposals
    assert proposals
    for proposal in proposals:
        assert proposal.status is ProposalStatus.PENDING
        # §6.4：审批通过 ≠ 生效，生效 ≠ 收益成立；这里必须停在最前
        assert proposal.status.value not in {"APPROVED", "APPLIED", "CONFIRMED"}
    # 入队结果写在进化阶段自己的产物里，归因阶段的原始提案保持原样（可对比）
    assert ctx.queued_proposals
    assert [p.proposal_id for p in ctx.queued_proposals] == [p.proposal_id for p in proposals]
    for queued in ctx.queued_proposals:
        assert queued.status is ProposalStatus.PENDING
        assert queued.lifecycle_event_refs  # 入队事件已留痕
    evolving = result.log.stages[-1]
    assert evolving.stage.value == "EVOLVING"
    assert evolving.llm_calls == 0  # §6：进化阶段不调用 LLM


# ---------------------------------------------------------------------------
# 7. Mock 边界
# ---------------------------------------------------------------------------


def test_no_real_llm_and_mock_boundary(scenario: dict[str, Any], rules_path: Path) -> None:
    result = _run(scenario, rules_path)
    boundary = result.log.mock_boundary
    assert boundary.llm is True
    assert boundary.probe is True
    assert boundary.metric is True
    assert boundary.persistence is True
    # 记录的是「模拟 LLM 客户端调用次数」，真实模型调用 0 次由 mock_boundary.llm 表达
    assert result.log.total_cost.llm_calls == 2


#: 允许引入网络客户端的模块（显式白名单，刻意写成具体文件而非目录）。
#:
#: 合流 qjh 后新增 ``evolve/tools/probe_http.py``：Probe 走 HTTP 直连是被测系统的
#: 对外契约（适配器协议），与 LLM 传输属于两类不同边界，因此分别登记而不是合并。
_HTTP_TRANSPORT_MODULES = frozenset({
    "evolve/llm/openai_compat.py",   # 真实模型服务（LLMClient 注入）
    "evolve/tools/probe_http.py",    # 探针 HTTP 传输（探针协议）
    "evolve/tools/dataset_catalog_http.py",  # 数据集目录 HTTP 传输（Dataset 接口）
    "evolve/tools/metric_http.py",  # Metric 任务 HTTP 传输（评测管理端接口）
    # 别克整合侧既有 HTTP 传输模块（迁移到整合目录后登记的既有实现）
    "adapters/generic_http.py",
    "adapters/reference/openkb.py",
    "probes/transport.py",
    "testing/mocks/delay_proxy.py",
    "evolve/eval_content_evolution.py",
})


def test_network_clients_only_in_declared_transport_module() -> None:
    """网络客户端只允许出现在显式白名单模块，其余源码继续禁止。

    框架期原守卫是「全包禁止 httpx/requests/openai/anthropic」。引入真实 LLM 客户端
    与探针 HTTP 传输后，守卫**不删除**，而是收窄为「显式白名单 + 全包黑名单」：

    * 白名单：``_HTTP_TRANSPORT_MODULES``——LLM 传输实现与 Probe HTTP 传输实现，
      都通过 Protocol 注入，业务代码不认识 HTTP；
    * 黑名单：任何位置仍不得出现 ``requests`` / ``openai`` / ``anthropic`` 等厂商 SDK。
    """
    import openkb_eval

    package_root = Path(openkb_eval.__file__).resolve().parent
    vendor_sdks = ("import requests", "import openai", "import anthropic")
    for path in package_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(package_root).as_posix()
        for token in vendor_sdks:
            assert token not in text, f"{relative} 引入了 {token}，与框架期 Mock 边界冲突"
        if relative not in _HTTP_TRANSPORT_MODULES:
            assert "import httpx" not in text, (
                f"{relative} 引入了 import httpx；网络传输只允许出现在 {sorted(_HTTP_TRANSPORT_MODULES)}"
            )
    # 白名单本身必须真实存在，避免守卫因改名而悄悄失效
    for allowed in _HTTP_TRANSPORT_MODULES:
        assert (package_root / allowed).is_file(), f"白名单模块 {allowed} 不存在"


# ---------------------------------------------------------------------------
# 8. 预算与终态
# ---------------------------------------------------------------------------


def test_budget_exceeded_is_recorded(scenario: dict[str, Any], rules_path: Path) -> None:
    """§7.8.4：达到上限后停止新增 LLM 动作，并以 BUDGET_EXCEEDED 收束。"""
    runner, _ = build_runner(
        scenario, rules_path=rules_path, run_id="RUN-T-BUDGET", llm_call_limit=1
    )
    result = runner.run(run_id="RUN-T-BUDGET", target_id=scenario["target_id"])
    assert result.log.terminal_state is AgentRunTerminalState.BUDGET_EXCEEDED
    assert result.log.total_cost.llm_calls == 1
    # §7.8.4「达到 90% 时发出警示」：上限 1 时警示线也是 1，且整轮只发一次
    warning_notes = [
        n for n in result.log.notes
        if n.error_code == "LLM_BUDGET_WARNING"
    ]
    assert len(warning_notes) == 1


def test_t0_level_does_not_start_diagnosis(scenario: dict[str, Any], rules_path: Path) -> None:
    """§1.3.1：T0 不启动完整诊断闭环，因此直接 NOT_SUPPORTED，而非预算耗尽。"""
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id="RUN-T-T0")
    result = runner.run(
        run_id="RUN-T-T0",
        target_id=scenario["target_id"],
        trigger_level=TriggerLevel.T0,
    )
    assert result.context.budget.zero_llm is True
    assert result.log.total_cost.llm_calls == 0
    assert result.log.terminal_state is AgentRunTerminalState.NOT_SUPPORTED
    assert result.log.stages == []
    codes = [n.error_code for n in result.log.notes]
    assert "LEVEL_NOT_SUPPORTED" in codes


def test_no_incident_terminates_without_llm(scenario: dict[str, Any], rules_path: Path) -> None:
    calm = copy.deepcopy(scenario)
    for point, value in zip(calm["metric_samples"][0]["points"], (0.86, 0.859, 0.858), strict=True):
        point["value"] = value
    result = _run(calm, rules_path)
    assert result.log.terminal_state is AgentRunTerminalState.NO_INCIDENT
    assert result.log.total_cost.llm_calls == 0
    assert [r.stage.value for r in result.log.stages] == ["PERCEIVING"]


def test_duplicate_metric_with_different_dataset_version_is_input_invalid(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    """§2.3.1：跨版本不得拼接为同一趋势。

    **合流 qjh 后的语义调整（2026-11-10）**：同一 ``metric_id`` 以不同
    ``dataset_version`` 重复出现，属于**输入结构非法**（``INPUT_INVALID``），
    而非「可比性判定不成立」（``COMPARISON_INVALID``）——后者用于「版本信息齐全
    但明确不可比」的情形。B 的感知阶段按此实现，故此处断言随之一并调整。

    真正的「可比但不可比」场景（逐点版本混入）仍由
    ``tests/unit/evolve/test_rules.py::test_window_not_covered_does_not_match``
    与感知阶段的 ``COMPARISON_INVALID`` 分支覆盖。
    """
    broken = copy.deepcopy(scenario)
    broken["metric_samples"].append(
        {**copy.deepcopy(broken["metric_samples"][0]), "dataset_version": "QA-D2@v2.3.0"}
    )
    result = _run(broken, rules_path)
    assert result.log.stages[0].status == "INPUT_INVALID"
    assert result.log.terminal_state is AgentRunTerminalState.ABORTED


# ---------------------------------------------------------------------------
# 9. 阶段状态与运行终态分离、装配校验、错误映射
# ---------------------------------------------------------------------------


def test_stage_status_is_separated_from_terminal_state(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    """末次获准的规划仍可校验；后续归因请求才被全局预算拦截。"""
    runner, _ = build_runner(
        scenario, rules_path=rules_path, run_id="RUN-T-BUDGET2", llm_call_limit=1
    )
    result = runner.run(run_id="RUN-T-BUDGET2", target_id=scenario["target_id"])
    planning = result.log.stages[1]
    assert result.log.terminal_state is AgentRunTerminalState.BUDGET_EXCEEDED
    assert planning.status == "PLAN_OK"
    assert planning.phase_status == "OK"
    assert planning.llm_calls == 1
    assert result.log.stages[-1].stage.value == "ATTRIBUTING"
    assert result.log.stages[-1].llm_calls == 0


def test_runner_rejects_missing_and_unknown_stages(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    """装配校验：空装配、多出未知阶段都必须显式报错，而不是静默忽略。

    只装配部分阶段（不报错）是为联调与单阶段测试服务：单轮路径按实际装配的
    ``STAGE_ORDER`` 子序列执行；多轮诊断循环仍要求感知/规划/行动/归因齐全。
    """
    runner, _ = build_runner(scenario, rules_path=rules_path, run_id="RUN-T-ASSEMBLY")
    stages = list(runner._stages.values())  # noqa: SLF001 - 测试意图是验证装配逻辑

    with pytest.raises(ValueError, match="缺少阶段实现"):
        EvalAgentRunner([])

    extra = EvolutionStage()
    extra.name = "TYPO_STAGE"  # type: ignore[assignment]
    with pytest.raises(ValueError, match="不在 STAGE_ORDER 中"):
        EvalAgentRunner([*stages, extra])


def test_invalid_attribution_output_is_not_reported_as_plan_failure(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    """归因输出结构非法 → 证据不足，而不是被主控误映射成 PLAN_FAILED。

    ``attribution_id`` / ``incident_ref`` 由系统给定（``merge_skeleton`` 回填），
    模型漏写不再算结构非法；这里改用无法回填的必填语义字段来构造非法结构。
    """
    broken = copy.deepcopy(scenario)
    broken["attribution"]["attribution"].pop("hypothesis")
    result = _run(broken, rules_path)
    assert result.log.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE
    assert [r.stage.value for r in result.log.stages][-1] == "ATTRIBUTING"


def test_all_steps_failing_ends_with_exec_failed(
    scenario: dict[str, Any], rules_path: Path
) -> None:
    """全部步骤不可恢复失败且无证据 → EXEC_FAILED（此前无测试覆盖）。"""
    from openkb_eval.agent_core.models import ToolLayer, ToolSideEffect, ToolSpec
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.agent_core.tool_result import ProbeErrorCode, ToolOutput
    from openkb_eval.evolve.demo import _render_mock_outputs, _to_samples
    from openkb_eval.evolve.llm.mock_client import MockLLMClient
    from openkb_eval.evolve.stages.action import ActionStage
    from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
    from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
    from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
    from openkb_eval.evolve.tools.base import MockToolBase

    class _FailingTool(MockToolBase):
        def __init__(self, name: str, code: int) -> None:
            self._code = code
            self.spec = ToolSpec(
                name=name,
                layer=ToolLayer.PROBE,
                params_schema={"type": "object"},
                side_effects=ToolSideEffect.READ_ONLY,
            )

        def _run(self, params: dict[str, Any]) -> ToolOutput:
            return ToolOutput(ok=False, error_code=self._code, error_message="injected")

    run_id = "RUN-T-EXECFAIL"
    registry = ToolRegistry()
    registry.register(_FailingTool("probe.audit", ProbeErrorCode.TIMEOUT))
    registry.register(_FailingTool("metric.run", ProbeErrorCode.RETRIEVAL_FAILED))
    registry.register(_FailingTool("probe.retrieve", ProbeErrorCode.TIMEOUT))
    client = MockLLMClient(_render_mock_outputs(run_id, scenario))
    runner = EvalAgentRunner(
        [
            PerceptionStage(
                FileRuleRepository(rules_path).load_active(),
                PerceptionInput(
                    target_id=scenario["target_id"],
                    metric_samples=tuple(_to_samples(s) for s in scenario["metric_samples"]),
                    trigger_type=TriggerType.METRIC_DROP,
                ),
            ),
            PlanningStage(
                client,
                registry,
                PlanningInput(
                    available_tools=tuple(s.name for s in registry.list_specs()),
                    capability_summary={},
                ),
            ),
            ActionStage(registry),
            AttributionStage(client, AttributionInput()),
            EvolutionStage(),
        ],
        llm_call_limit=10,
        rules_version="test",
        # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id=run_id),
    )
    result = runner.run(run_id=run_id, target_id=scenario["target_id"])
    assert result.log.terminal_state is AgentRunTerminalState.EXEC_FAILED
    assert result.context.action_report is not None
    assert result.context.action_report.evidence == []


# ---------------------------------------------------------------------------
# 10. 入口配置错误必须按 README 口径返回 2，而不是 traceback 退出码 1
# ---------------------------------------------------------------------------


def test_demo_main_returns_2_on_config_error(tmp_path: Path) -> None:
    from openkb_eval.evolve.demo import main

    missing = tmp_path / "not-exists.yaml"
    assert main(["--scenario", str(missing)]) == 2
    assert main(["--rules", str(missing)]) == 2

    broken = tmp_path / "broken.yaml"
    broken.write_text("a: [1, 2\n", encoding="utf-8")
    assert main(["--scenario", str(broken)]) == 2


# ---------------------------------------------------------------------------
# 11. 工具失败契约（2026-10-27 收敛）
#     A 成功 / B 直接返回 ok=False / C 抛 ToolCallFailed
#     注意：B 类工具**不继承 MockToolBase**，否则会被基类转成异常而退化为路径 C。
# ---------------------------------------------------------------------------


class _PlainTool:
    """不继承 MockToolBase、不做任何失败转换的最小实现（用于覆盖执行器兜底）。"""

    def __init__(self, name: str) -> None:
        self.spec = ToolSpec(
            name=name,
            layer=ToolLayer.PROBE,
            params_schema={"type": "object"},
            side_effects=ToolSideEffect.READ_ONLY,
        )

    def invoke(self, params: dict[str, Any]) -> Any:  # 子类各自实现
        raise NotImplementedError


class _OkTool(_PlainTool):
    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(ok=True, payload={"echo": True}, summary="mock ok")


class _OkFalseTool(_PlainTool):
    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(
            ok=False,
            error_code=ProbeErrorCode.RETRIEVAL_FAILED,
            error_message="工具直接返回 ok=False",
        )


class _OkFalseNoCodeTool(_PlainTool):
    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(ok=False)  # 既失败又没给错误码 → 契约违例


class _RaiseTool(_PlainTool):
    def invoke(self, params: dict[str, Any]) -> ToolOutput:
        raise ToolCallFailed(
            "探针超时", probe=self.spec.name, error_code=str(ProbeErrorCode.TIMEOUT)
        )


class _WrongTypeTool(_PlainTool):
    def invoke(self, params: dict[str, Any]) -> Any:
        return {"ok": True}  # 返回类型不符合契约


def _run_with_tools(
    tool_factory: type[_PlainTool],
    rules_path: Path,
    run_id: str,
) -> AgentRunResult:
    """用同一类工具替换三个探针位，跑完整五阶段，返回运行结果。"""
    from openkb_eval.agent_core.registry import ToolRegistry
    from openkb_eval.evolve.demo import _render_mock_outputs, _to_samples
    from openkb_eval.evolve.llm.mock_client import MockLLMClient
    from openkb_eval.evolve.stages.action import ActionStage
    from openkb_eval.evolve.stages.attribution import AttributionInput, AttributionStage
    from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage
    from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage

    scenario = yaml.safe_load(
        (
            Path(__file__).resolve().parents[3] / "fixtures" / "scenario_cross_domain_recall.yaml"
        ).read_text(encoding="utf-8")
    )
    registry = ToolRegistry()
    for name in ("probe.audit", "metric.run", "probe.retrieve"):
        registry.register(tool_factory(name))
    client = MockLLMClient(_render_mock_outputs(run_id, scenario))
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
                client,
                registry,
                PlanningInput(
                    available_tools=tuple(s.name for s in registry.list_specs()),
                    capability_summary={},
                ),
            ),
            ActionStage(registry),
            AttributionStage(client, AttributionInput()),
            EvolutionStage(),
        ],
        llm_call_limit=10,
        rules_version="contract-test",
        # D-1 / v3.3 §7.14：计划引用数据集，Runner 需持有目录快照。
        catalog_snapshot=_mock_catalog_snapshot(scenario, run_id=run_id),
    )
    return runner.run(run_id=run_id, target_id=str(scenario["target_id"]))


def test_path_a_success_records_ok_and_evidence(rules_path: Path) -> None:
    """路径 A：正常成功 → 步骤 OK、生成证据、终态不因工具而失败。"""
    result = _run_with_tools(_OkTool, rules_path, "RUN-A-OK")
    assert result.context.action_report is not None
    steps = result.context.action_report.steps
    assert steps and all(s.status is StepStatus.OK for s in steps)
    assert all(s.error_code is None for s in steps)
    assert len(result.context.evidence) == len(steps)


def test_path_b_ok_false_is_not_treated_as_success(rules_path: Path) -> None:
    """路径 B：工具直接返回 ok=False（不经 MockToolBase）→ 必须判失败且不生成证据。"""
    result = _run_with_tools(_OkFalseTool, rules_path, "RUN-B-OKFALSE")
    assert result.context.action_report is not None
    steps = result.context.action_report.steps
    assert steps
    # 步骤不得是 OK
    assert all(s.status is not StepStatus.OK for s in steps)
    assert all(s.status is StepStatus.FAILED for s in steps)
    # 不得生成成功证据
    assert result.context.evidence == []
    assert all(s.evidence_refs == [] for s in steps)
    # 错误码与错误信息得到保留
    assert all(s.error_code == str(ProbeErrorCode.RETRIEVAL_FAILED) for s in steps)
    assert all("ok=False" in (s.error_message or "") for s in steps)
    # 运行记录不得把失败伪装成成功
    assert result.log.terminal_state is AgentRunTerminalState.EXEC_FAILED
    acting = [r for r in result.log.stages if r.stage.value == "ACTING"][0]
    assert acting.status == "EXEC_FAILED"
    assert acting.phase_status == "EXEC_FAILED"
    # 归因阶段未被执行（运行在行动阶段终止）
    assert [r.stage.value for r in result.log.stages] == ["PERCEIVING", "PLANNING", "ACTING"]


def test_path_b_missing_error_code_is_contract_violation(rules_path: Path) -> None:
    """路径 B 变体：ok=False 且未给错误码 → 记契约违例，仍不伪装成功。"""

    result = _run_with_tools(_OkFalseNoCodeTool, rules_path, "RUN-B-NOCODE")
    assert result.context.action_report is not None
    steps = result.context.action_report.steps
    assert all(s.status is StepStatus.FAILED for s in steps)
    assert all(s.error_code == CONTRACT_VIOLATION for s in steps)
    assert result.context.evidence == []
    assert result.log.terminal_state is AgentRunTerminalState.EXEC_FAILED


def test_path_b_wrong_return_type_is_contract_violation(rules_path: Path) -> None:
    """返回类型不是 ToolOutput 时也不能被当成功（防御性类型检查）。"""

    result = _run_with_tools(_WrongTypeTool, rules_path, "RUN-B-TYPE")
    assert result.context.action_report is not None
    steps = result.context.action_report.steps
    assert all(s.status is StepStatus.FAILED for s in steps)
    assert all(s.error_code == CONTRACT_VIOLATION for s in steps)
    assert result.context.evidence == []


def test_path_c_raise_keeps_error_mapping(rules_path: Path) -> None:
    """路径 C：抛 ToolCallFailed → 既有错误映射不回归（1001 → FAILED）。"""
    result = _run_with_tools(_RaiseTool, rules_path, "RUN-C-RAISE")
    assert result.context.action_report is not None
    steps = result.context.action_report.steps
    assert all(s.status is StepStatus.FAILED for s in steps)
    assert all(s.error_code == str(ProbeErrorCode.TIMEOUT) for s in steps)
    assert all("超时" in (s.error_message or "") for s in steps)
    assert result.context.evidence == []
    assert result.log.terminal_state is AgentRunTerminalState.EXEC_FAILED
