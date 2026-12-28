"""A2-2 补查任务机制专项测试（A2-2-05）。

覆盖：结构化补查任务生成与编号、非法任务处理、check_ref 关联校验、
checks_addressed 基于 check_ref 而非工具名、执行反馈四层事实、归因回指。
"""

from __future__ import annotations

import json
from typing import Any

from openkb_eval.agent_core.models import (
    ActionReport,
    Attribution,
    AttributionStatus,
    EvalRecipe,
    EvidenceRef,
    EvidenceSource,
    RecipeStep,
    StepResult,
    StepStatus,
    TriggerLevel,
)
from openkb_eval.evolve.context import BudgetLedger, RoundRecord, RunContext, utcnow
from openkb_eval.evolve.context_builder import (
    _parse_check_tasks,
    build_check_feedback,
    build_pending_check_tasks,
)
from openkb_eval.evolve.stages.attribution import assign_check_ids
from openkb_eval.evolve.validator import PlanValidator


def _attr(proposed_checks: list[Any], needs: bool = True) -> Attribution:
    return Attribution(
        attribution_id="ATTR-1",
        incident_ref="INC-1",
        status=AttributionStatus.INSUFFICIENT_EVIDENCE,
        hypothesis="证据不足",
        needs_further_probe=needs,
        proposed_checks=proposed_checks,
    )


def _ctx(round_no: int = 1) -> RunContext:
    ctx = RunContext(
        run_id="RUN-A22", target_id="SYS", trigger_level="T2",
        trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
    )
    ctx.round = round_no
    return ctx


# 1. 归因输出合法结构化补查任务，编号跨轮唯一 ---------------------------------

def test_assign_check_ids_numbers_uniquely() -> None:
    a = _attr([
        {"target": "查抽取符合率", "expected_evidence": "符合率明细", "tool": "probe.audit"},
        {"target": "查分桶召回", "expected_evidence": "分桶统计"},
    ])
    out = assign_check_ids(a, round_no=1)
    ids = [json.loads(x)["check_id"] for x in out.proposed_checks]
    assert ids == ["R1-CHK-01", "R1-CHK-02"]
    assert out.needs_further_probe is True
    # 跨轮编号唯一（同一运行内 round 递增）
    out2 = assign_check_ids(a, round_no=2)
    assert [json.loads(x)["check_id"] for x in out2.proposed_checks] == ["R2-CHK-01", "R2-CHK-02"]


# 2. 非法任务 / 缺必要字段被正确处理 -----------------------------------------

def test_assign_check_ids_drops_invalid() -> None:
    a = _attr(["旧自由文本", {"target": "", "expected_evidence": ""}, "模型服务恢复后重新归因"])
    out = assign_check_ids(a, round_no=1)
    assert out.proposed_checks == []
    assert out.needs_further_probe is False  # 无有效补查方向 → 不无目的循环


def test_assign_check_ids_keeps_valid_drops_invalid() -> None:
    a = _attr([
        {"target": "查 X", "expected_evidence": "X 证据"},
        "旧自由文本",
    ])
    out = assign_check_ids(a, round_no=1)
    assert len(out.proposed_checks) == 1
    assert json.loads(out.proposed_checks[0])["target"] == "查 X"


# 3. check_ref 关联校验 ------------------------------------------------------

def _recipe(check_ref: str = "", tool: str = "probe.retrieve") -> EvalRecipe:
    return EvalRecipe(
        recipe_id="RCP-1", incident_ref="INC-1", intent="补查",
        steps=[RecipeStep(
            step_id=1, tool=tool, params={}, purpose="补查", expected_evidence="e",
            stop_condition="s", check_ref=check_ref,
        )],
    )


def test_plan_validator_rejects_invalid_check_ref() -> None:
    from openkb_eval.agent_core.registry import ToolRegistry
    reg = ToolRegistry()
    validator = PlanValidator(reg, valid_check_ids=["R1-CHK-01"])
    outcome = validator.validate(_recipe(check_ref="R1-CHK-99"), budget=_budget())
    assert not outcome.ok
    assert any("check_ref" in e for e in outcome.errors)


def test_plan_validator_accepts_valid_check_ref() -> None:
    from openkb_eval.agent_core.registry import ToolRegistry
    reg = ToolRegistry()
    # 用未注册工具会被拦，故此处只断言 check_ref 校验本身不额外报错：
    # 传入合法 check_ref 时错误中不含 check_ref 相关。
    validator = PlanValidator(reg, valid_check_ids=["R1-CHK-01"])
    outcome = validator.validate(_recipe(check_ref="R1-CHK-01"), budget=_budget())
    assert not any("check_ref" in e for e in outcome.errors)


def _budget():
    from openkb_eval.evolve.context import BudgetLedger
    return BudgetLedger(llm_call_limit=40)


# 4. checks_addressed 基于 check_ref 而非工具名 ---------------------------------

def _step(check_ref: str = "", tool: str = "probe.retrieve", step_id: int = 1) -> RecipeStep:
    return RecipeStep(step_id=step_id, tool=tool, params={}, purpose="p",
                      expected_evidence="e", stop_condition="s", check_ref=check_ref)


def _report(status: StepStatus = StepStatus.OK, refs: list[str] | None = None) -> ActionReport:
    return ActionReport(
        recipe_id="RCP-1",
        steps=[StepResult(step_id=1, tool="probe.retrieve", status=status,
                          evidence_refs=refs or [], is_mock=True)],
    )


def test_checks_addressed_true_when_check_ref_and_executed() -> None:
    ctx = _ctx(round_no=2)
    ctx.recipe = EvalRecipe(recipe_id="R", incident_ref="INC-1", intent="i",
                            steps=[_step(check_ref="R1-CHK-01")])
    ctx.action_report = _report(StepStatus.OK, refs=["EV-01"])
    prev = [json.dumps({"check_id": "R1-CHK-01", "target": "t", "expected_evidence": "e"})]
    assert ctx.checks_addressed(tuple(prev)) is True


def test_checks_addressed_false_same_tool_no_ref() -> None:
    """同类工具但未引用补查任务（check_ref 空）→ 不误判为响应补查。"""
    ctx = _ctx(round_no=2)
    ctx.recipe = EvalRecipe(recipe_id="R", incident_ref="INC-1", intent="i",
                            steps=[_step(check_ref="", tool="probe.retrieve")])
    ctx.action_report = _report(StepStatus.OK, refs=["EV-01"])
    prev = [json.dumps({"check_id": "R1-CHK-01", "target": "t", "expected_evidence": "e"})]
    assert ctx.checks_addressed(tuple(prev)) is False


def test_checks_addressed_false_planned_but_skipped() -> None:
    """仅有计划（check_ref 引用）但预算跳过 → 不算实际尝试。"""
    ctx = _ctx(round_no=2)
    ctx.recipe = EvalRecipe(recipe_id="R", incident_ref="INC-1", intent="i",
                            steps=[_step(check_ref="R1-CHK-01")])
    ctx.action_report = _report(StepStatus.SKIPPED_BY_BUDGET)
    prev = [json.dumps({"check_id": "R1-CHK-01", "target": "t", "expected_evidence": "e"})]
    assert ctx.checks_addressed(tuple(prev)) is False


# 5. 执行反馈四层事实 --------------------------------------------------------

def test_check_feedback_four_levels() -> None:
    ctx = _ctx(round_no=2)
    ctx.recipe = EvalRecipe(
        recipe_id="R", incident_ref="INC-1", intent="i",
        steps=[
            _step(check_ref="R1-CHK-01", tool="probe.retrieve", step_id=1),
            _step(check_ref="R1-CHK-02", tool="probe.audit", step_id=2),
        ],
    )
    ctx.action_report = ActionReport(
        recipe_id="R",
        steps=[
            StepResult(step_id=1, tool="probe.retrieve", status=StepStatus.OK,
                       evidence_refs=["EV-01"], is_mock=True),
            StepResult(step_id=2, tool="probe.audit", status=StepStatus.SKIPPED_BY_BUDGET,
                       evidence_refs=[], is_mock=True),
        ],
        evidence=[
            EvidenceRef(evidence_id="EV-01", source=EvidenceSource.PROBE_RAW,
                        locator="mock://probe.retrieve/step-1", produced_by_step=1,
                        summary="检索命中", is_mock=True),
        ],
    )
    ctx.history.append(RoundRecord(
        round=1, attribution_status="INSUFFICIENT_EVIDENCE",
        proposed_checks=(
            json.dumps({"check_id": "R1-CHK-01", "target": "查检索", "expected_evidence": "命中证据"}),
            json.dumps({"check_id": "R1-CHK-02", "target": "查审计", "expected_evidence": "语料版本"}),
        ),
    ))
    fb = build_check_feedback(ctx)
    assert len(fb) == 2
    chk1 = next(x for x in fb if x["check_id"] == "R1-CHK-01")
    assert chk1["planned"] is True and chk1["attempted"] is True and chk1["evidence_gained"] is True
    chk2 = next(x for x in fb if x["check_id"] == "R1-CHK-02")
    assert chk2["planned"] is True and chk2["attempted"] is False and chk2["evidence_gained"] is False


# 6. 下一轮规划读取并关联补查任务 ---------------------------------------------

def test_pending_check_tasks_returns_last_round_tasks() -> None:
    ctx = _ctx(round_no=2)
    ctx.history.append(RoundRecord(
        round=1, attribution_status="INSUFFICIENT_EVIDENCE",
        proposed_checks=(
            json.dumps({"check_id": "R1-CHK-01", "target": "查 X", "expected_evidence": "X 证据", "tool": "probe.audit"}),
        ),
    ))
    tasks = build_pending_check_tasks(ctx)
    assert tasks == [{
        "check_id": "R1-CHK-01", "target": "查 X",
        "expected_evidence": "X 证据", "tool": "probe.audit",
    }]
    assert _parse_check_tasks(ctx.history[0]) == tasks


def test_pending_check_tasks_empty_when_no_history() -> None:
    ctx = _ctx(round_no=1)
    assert build_pending_check_tasks(ctx) == []


# 8. 持久化：补查任务 + check_ref 可回查（T04） ---------------------------------

def test_check_tasks_persist_to_sqlite(tmp_path) -> None:
    """两轮 scripted 闭环后，proposed_checks_json 与 steps_json.check_ref 可回查。"""
    import sqlite3
    from contextlib import closing

    from openkb_eval.evolve.demo import DEFAULT_RULES, DEFAULT_SCENARIO, load_scenario
    from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
    from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse

    class _Client:
        def __init__(self, incident_ref: str) -> None:
            self.incident_ref = incident_ref
            self.plan = 0
            self.attr = 0

        def complete(self, request: LLMRequest, budget: Any) -> LLMResponse:
            budget.consume_llm_call()
            if request.schema_name == "EvalRecipe":
                self.plan += 1
                # 第 2 轮换不同 query（同 tool 但参数不同），避免与第 1 轮相同动作
                # 被 A2-3 重复校验拦截，同时携带 check_ref 关联补查任务。
                params = {"query": "x", "k": 5} if self.plan == 1 else {"query": "y", "k": 5}
                steps = [{
                    "step_id": 1, "tool": "probe.retrieve", "params": params,
                    "purpose": "p", "expected_evidence": "e", "stop_condition": "s",
                    "check_ref": "R1-CHK-01" if self.plan > 1 else "",
                }]
                return LLMResponse(raw={
                    "recipe_id": f"RCP-{self.plan}", "incident_ref": self.incident_ref,
                    "intent": "i", "steps": steps, "dataset_refs": [],
                    "sampling_intent": {"sample_size": None, "stratification": [], "rationale": ""},
                    "rationale": "r",
                }, model="m", tokens_in=1, tokens_out=1)
            self.attr += 1
            return LLMResponse(raw={
                "attribution": {
                    "attribution_id": f"ATTR-{self.attr}", "incident_ref": self.incident_ref,
                    "status": "INSUFFICIENT_EVIDENCE", "root_cause_class": None,
                    "hypothesis": "h", "evidence_chain": [], "contradicting_evidence": [],
                    "missing_evidence": ["m"], "confidence_note": "c",
                    "needs_further_probe": True,
                    "proposed_checks": [
                        {"target": "查 ACL", "expected_evidence": "ACL 版本", "tool": "probe.audit"},
                    ],
                    "source_run_ids": ["RUN-1"],
                },
                "change_proposals": [],
            }, model="m", tokens_in=1, tokens_out=1)

    scenario = load_scenario(DEFAULT_SCENARIO)
    db_path = tmp_path / "a2_2.sqlite"
    with closing(sqlite3.connect(str(db_path))) as conn:
        runtime = HandoffEvolutionRuntime(conn, tmp_path / "payloads")
        run_id = "RUN-A22-P"
        client = _Client(f"INC-{run_id}")
        result = runtime.run(
            scenario, run_id=run_id, rules_path=DEFAULT_RULES,
            max_rounds=2, llm_call_limit=8, trigger_level=TriggerLevel.T2,
            is_mock=True, llm_client=client, target_state={"retrieve_top_k": 5},
        )
        assert result.context.round == 2
        attr_rows = list(conn.execute(
            "SELECT proposed_checks_json FROM attribution_record ORDER BY id"
        ))
        assert len(attr_rows) >= 2
        for (pchk,) in attr_rows:
            tasks = json.loads(pchk or "[]")
            assert any("check_id" in t for t in tasks), f"缺 check_id: {tasks}"
        recipe_rows = list(conn.execute("SELECT steps_json FROM eval_recipe ORDER BY round"))
        # 第 2 轮计划（round=2）应含 check_ref=R1-CHK-01
        assert any(
            any(step.get("check_ref") == "R1-CHK-01" for step in json.loads(s))
            for (s,) in recipe_rows
        ), "steps_json 未持久化 check_ref=R1-CHK-01"
