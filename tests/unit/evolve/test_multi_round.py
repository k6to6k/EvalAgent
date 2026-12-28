"""多轮诊断循环骨架测试（Runner 多轮结构，方案 A：占位回边信号）。

覆盖：
- 多轮循环能转起来：第 1 轮证据不足 → 回边 → 第 2 轮；
- 每轮在 ``RunContext.history`` 留下 RoundRecord，轮次号正确；
- ``StageRecord.round`` 标记所属轮次；
- 预算跨轮累计（llm_calls 累加，不重置）；
- 达到 ``max_rounds`` 仍证据不足时，收敛为 ``INSUFFICIENT_EVIDENCE`` 终态；
- ``max_rounds=1`` 时行为与原有单轮路径一致（回归保护）。

回边信号说明（方案 A）：当前以归因阶段 ``status == INSUFFICIENT_EVIDENCE`` 作为
「需继续取证」的占位锚点；真实智能回边待 Attribution（第 5 周）完善后接入。
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from openkb_eval.agent_core.models import AgentRunTerminalState
from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, build_runner


def _load_scenario() -> dict[str, Any]:
    return yaml.safe_load(Path(DEFAULT_SCENARIO).read_text(encoding="utf-8"))


def _scenario_with_insufficient_attribution() -> dict[str, Any]:
    """把场景的归因输出改为「证据不足 + 有效结构化补查任务」，且不产生提案。

    A2-3：回边依赖有效补查任务（check_id/target），degraded 的自由文本不再回边。
    """
    scenario = copy.deepcopy(_load_scenario())
    attr = scenario["attribution"]["attribution"]
    attr["status"] = "INSUFFICIENT_EVIDENCE"
    attr["evidence_chain"] = []
    attr["needs_further_probe"] = True
    attr["proposed_checks"] = [
        {"target": "核查语料与索引变更", "expected_evidence": "语料版本与变更记录"},
    ]
    scenario["attribution"]["change_proposals"] = []
    return scenario


def _run(scenario: dict[str, Any], *, run_id: str, max_rounds: int, llm_call_limit: int = 20):
    runner, _ = build_runner(
        scenario,
        rules_path=DEFAULT_RULES,
        run_id=run_id,
        llm_call_limit=llm_call_limit,
        max_rounds=max_rounds,
        # G3：demo 场景含 retrieval_config 提案，提供真实检索状态让 before 校验通过。
        target_state={"retrieve_top_k": 5},
    )
    return runner.run(
        run_id=run_id,
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_source="pytest",
    )


# ---------------------------------------------------------------------------
# 1. 多轮循环能转起来（回边）
# ---------------------------------------------------------------------------


def test_two_rounds_when_attribution_insufficient() -> None:
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-001", max_rounds=2)

    ctx = result.context
    # 跑满 2 轮：第 1 轮证据不足 → 回边 → 第 2 轮仍不足 → 达上限收敛
    assert ctx.round == 2
    assert len(ctx.history) == 2
    assert [r.round for r in ctx.history] == [1, 2]
    assert all(r.need_replan for r in ctx.history)
    assert ctx.terminal_state is AgentRunTerminalState.INSUFFICIENT_EVIDENCE


def test_history_records_plan_ref_and_evidence_count() -> None:
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-002", max_rounds=2)
    for record in result.context.history:
        assert record.plan_ref  # 每轮都有计划引用
        assert record.evidence_count >= 0
        assert record.attribution_status == AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value


# ---------------------------------------------------------------------------
# 2. StageRecord 带轮次标签
# ---------------------------------------------------------------------------


def test_stage_records_carry_round_tag() -> None:
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-003", max_rounds=2)

    by_stage: dict[str, set[int]] = {}
    for rec in result.log.stages:
        by_stage.setdefault(rec.stage.value, set()).add(rec.round)

    # 每轮完整执行「感知→规划→行动→归因」（DECIDED-06），四个阶段都出现两轮
    for name in ("PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING"):
        assert by_stage[name] == {1, 2}


# ---------------------------------------------------------------------------
# 3. 预算跨轮累计
# ---------------------------------------------------------------------------


def test_budget_accumulates_across_rounds() -> None:
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-004", max_rounds=2)
    # 两轮规划 + 两轮归因都会调用 Mock LLM，累计计数应 > 单轮
    assert result.context.budget.llm_calls >= 4
    # 运行日志总成本与上下文账本一致
    assert result.log.total_cost.llm_calls == result.context.budget.llm_calls


# ---------------------------------------------------------------------------
# 4. max_rounds=1 回归保护（与原有单轮路径一致）
# ---------------------------------------------------------------------------


def test_single_round_still_runs_five_stages() -> None:
    scenario = _load_scenario()  # 正常场景（证据充分）
    result = _run(scenario, run_id="RUN-MR-005", max_rounds=1)
    stages = [rec.stage.value for rec in result.log.stages]
    assert stages == ["PERCEIVING", "PLANNING", "ACTING", "ATTRIBUTING", "EVOLVING"]
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED
    assert result.context.history == []  # 单轮不写多轮历史


def test_sufficient_evidence_breaks_loop_and_runs_evolution() -> None:
    """若归因证据充分，多轮循环第 1 轮后即 break 并进入进化阶段。"""
    scenario = _load_scenario()  # 正常场景：SUFFICIENT_EVIDENCE
    result = _run(scenario, run_id="RUN-MR-006", max_rounds=3)

    assert result.context.round == 1
    assert len(result.context.history) == 1
    assert result.context.history[0].need_replan is False
    stages = [rec.stage.value for rec in result.log.stages]
    assert stages[-1] == "EVOLVING"
    assert result.log.terminal_state is AgentRunTerminalState.COMPLETED


# ---------------------------------------------------------------------------
# 5. 证据内容比对（方案 B）：证据无更新 → 停止继续取证
# ---------------------------------------------------------------------------


def test_evidence_ids_are_recorded_per_round() -> None:
    """每轮 RoundRecord 都应记录证据 ID 集合（排序去重）。"""
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-007", max_rounds=3)
    for record in result.context.history:
        assert isinstance(record.evidence_ids, tuple)
        # 排序且去重
        assert record.evidence_ids == tuple(sorted(record.evidence_ids))


def test_duplicate_action_rejected_on_replan() -> None:
    """A2-3：证据不足但第 2 轮计划复现第 1 轮相同动作时，被重复动作校验拦截。

    旧「无新证据即停止」已由 A2-3 契约取代：无新证据不再单独终止，而由
    重复动作校验在执行前识别无意义重复（相同工具+相同参数，历史 OK）。
    """
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-008", max_rounds=5)

    # 第 2 轮规划复现相同动作 → 确定性校验拒绝「无意义重复取证」
    assert any(
        "无意义重复" in (n.get("message") or "")
        or any("无意义重复" in (e or "") for e in n.get("errors", []) if e)
        for n in result.context.notes
    ) or any(
        "无意义重复" in (e or "")
        for n in result.context.notes
        for e in (n.get("errors") or [])
    )
    assert result.context.terminal_state in (
        AgentRunTerminalState.PLAN_FAILED,
        AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
    )


# ---------------------------------------------------------------------------
# 6. 按轮隔离：每轮完整产物独立留存，不被下一轮覆盖
# ---------------------------------------------------------------------------


def test_round_products_are_isolated_per_round() -> None:
    """每轮 RoundRecord 保存完整产物；两轮的计划/行动/归因对象互不覆盖。"""
    scenario = _scenario_with_insufficient_attribution()
    result = _run(scenario, run_id="RUN-MR-009", max_rounds=2)
    history = result.context.history

    assert len(history) == 2
    for record in history:
        # 每轮至少保留计划与行动产物
        assert record.recipe is not None
        assert record.action_report is not None
        # 归因证据不足时，AttributionStage 不产出 attribution_output（当前实现的真实状态）

    # 关键：两轮的计划/行动对象是两个不同实例，未被后者覆盖
    assert history[0].recipe is not history[1].recipe
    assert history[0].action_report is not history[1].action_report

    # 历史记录中的产物与当前上下文一致（当前 = 最后一轮）
    assert history[-1].recipe is result.context.recipe
    assert history[-1].action_report is result.context.action_report


def test_single_round_does_not_write_history_products() -> None:
    """单轮路径不写多轮历史（回归保护）。"""
    scenario = _load_scenario()
    result = _run(scenario, run_id="RUN-MR-010", max_rounds=1)
    assert result.context.history == []


def test_stage_observer_reports_stages_in_order_single_round() -> None:
    """阶段观察回调：单轮路径按 STAGE_ORDER 收到每个已装配阶段的回调，round=1。"""
    scenario = _load_scenario()
    seen: list[tuple[str, int]] = []

    def observer(stage_name: Any, rnd: int) -> None:
        seen.append((stage_name.value, rnd))

    runner, _ = build_runner(
        scenario,
        rules_path=DEFAULT_RULES,
        run_id="RUN-MR-OBS-1",
        llm_call_limit=20,
        max_rounds=1,
        stage_observer=observer,
    )
    runner.run(
        run_id="RUN-MR-OBS-1",
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_source="pytest",
    )
    # 至少覆盖感知→规划→行动，且顺序正确；全部 round=1。
    names = [name for name, _ in seen]
    assert names[:3] == ["PERCEIVING", "PLANNING", "ACTING"]
    assert all(rnd == 1 for _, rnd in seen)


def test_stage_observer_reports_round_number_multi_round() -> None:
    """阶段观察回调：多轮回边时，第 2 轮的阶段回调带 round=2。"""
    scenario = _scenario_with_insufficient_attribution()
    seen: list[tuple[str, int]] = []

    def observer(stage_name: Any, rnd: int) -> None:
        seen.append((stage_name.value, rnd))

    runner, _ = build_runner(
        scenario,
        rules_path=DEFAULT_RULES,
        run_id="RUN-MR-OBS-2",
        llm_call_limit=20,
        max_rounds=2,
        stage_observer=observer,
    )
    runner.run(
        run_id="RUN-MR-OBS-2",
        target_id=str(scenario.get("target_id", "SYS-MOCK-001")),
        trigger_source="pytest",
    )
    rounds = sorted({rnd for _, rnd in seen})
    assert rounds == [1, 2]
