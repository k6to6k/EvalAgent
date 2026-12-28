"""A2-3 多轮控制机制专项测试。

覆盖：action_key 去重、PlanValidator 重复动作拦截、证据增量跨轮比较
（A→B→A / 编号变化但内容相同 / 无法比较）、Runner 无有效补查任务停止等。
"""

from __future__ import annotations

from typing import Any

from openkb_eval.agent_core.models import (
    ActionReport,
    EvalRecipe,
    EvidenceRef,
    EvidenceSource,
    RecipeStep,
    StepResult,
    StepStatus,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.context import (
    BudgetLedger,
    RunContext,
    action_key,
    evidence_content_digest,
    utcnow,
)
from openkb_eval.evolve.validator import PlanValidator


def _ctx(round_no: int = 1) -> RunContext:
    ctx = RunContext(
        run_id="RUN-A23", target_id="SYS", trigger_level="T2",
        trigger_source="pytest", trigger_time=utcnow(), budget=BudgetLedger(),
    )
    ctx.round = round_no
    return ctx


def _evidence(eid: str, summary: str, step: int = 1, locator: str = "mock://probe.retrieve/step-1") -> EvidenceRef:
    return EvidenceRef(
        evidence_id=eid, source=EvidenceSource.PROBE_RAW, locator=locator,
        supports="s", produced_by_step=step, summary=summary, is_mock=True,
    )


# 1. action_key 去重 ----------------------------------------------------------

def test_action_key_normalizes_params_order() -> None:
    a = action_key("probe.retrieve", {"query": "x", "k": 5})
    b = action_key("probe.retrieve", {"k": 5, "query": "x"})
    assert a == b  # 字典顺序无关


def test_action_key_differs_on_params() -> None:
    assert action_key("probe.retrieve", {"query": "x", "k": 5}) != action_key(
        "probe.retrieve", {"query": "y", "k": 5}
    )


def test_action_key_differs_on_tool() -> None:
    assert action_key("probe.retrieve", {"q": 1}) != action_key("probe.audit", {"q": 1})


# 2. PlanValidator 重复动作拦截 -----------------------------------------------

def _recipe(params: dict[str, Any], check_ref: str = "") -> EvalRecipe:
    return EvalRecipe(
        recipe_id="R", incident_ref="INC-1", intent="i",
        steps=[RecipeStep(step_id=1, tool="probe.retrieve", params=params,
                          purpose="p", expected_evidence="e", stop_condition="s",
                          check_ref=check_ref)],
    )


def _validator(historical: list[dict[str, Any]] | None) -> PlanValidator:
    reg = ToolRegistry()
    return PlanValidator(reg, historical_actions=historical)


def _budget() -> BudgetLedger:
    return BudgetLedger(llm_call_limit=40)


def test_validator_rejects_duplicate_ok_action() -> None:
    hist = [{"action_key": action_key("probe.retrieve", {"query": "x", "k": 5}), "status": "OK"}]
    v = _validator(hist)
    out = v.validate(_recipe({"query": "x", "k": 5}), budget=_budget())
    assert not out.ok
    assert any("无意义重复" in e for e in out.errors)


def test_validator_allows_different_params() -> None:
    hist = [{"action_key": action_key("probe.retrieve", {"query": "x", "k": 5}), "status": "OK"}]
    v = _validator(hist)
    out = v.validate(_recipe({"query": "y", "k": 5}), budget=_budget())
    assert not any("无意义重复" in e for e in out.errors)


def test_validator_allows_failed_retry() -> None:
    """历史 FAILED / NOT_SUPPORTED / SKIPPED 不拦截（沿用既有重试规则）。"""
    hist = [
        {"action_key": action_key("probe.retrieve", {"query": "x", "k": 5}), "status": "FAILED"},
        {"action_key": action_key("probe.audit", {}), "status": "NOT_SUPPORTED"},
    ]
    v = _validator(hist)
    out = v.validate(_recipe({"query": "x", "k": 5}), budget=_budget())
    assert not any("无意义重复" in e for e in out.errors)


# 3. 证据增量跨轮比较 ----------------------------------------------------------

def test_evidence_delta_a_b_a_duplicate() -> None:
    """三轮证据 A→B→A：第 3 轮的 A 应识别为重复（不是仅相邻比较）。"""
    ctx = _ctx(round_no=3)
    from openkb_eval.evolve.context import RoundRecord
    r1 = RoundRecord(round=1, attribution_status="x",
                     action_report=ActionReport(recipe_id="r", steps=[],
                                                evidence=[_evidence("EV-01", "内容A")]))
    r2 = RoundRecord(round=2, attribution_status="x",
                     action_report=ActionReport(recipe_id="r", steps=[],
                                                evidence=[_evidence("EV-02", "内容B")]))
    ctx.history.extend([r1, r2])
    ctx.action_report = ActionReport(recipe_id="r", steps=[],
                                     evidence=[_evidence("EV-03", "内容A")])
    delta = ctx.build_evidence_delta()
    assert delta["evidence_updated"] is False
    assert delta["duplicate_evidence_refs"] == ["EV-03"]


def test_evidence_delta_same_content_diff_id() -> None:
    """证据编号改变但观测内容相同 → 识别为重复（content_digest 不含 evidence_id）。"""
    ctx = _ctx(round_no=2)
    from openkb_eval.evolve.context import RoundRecord
    r1 = RoundRecord(round=1, attribution_status="x",
                     action_report=ActionReport(recipe_id="r", steps=[],
                                                evidence=[_evidence("EV-01", "相同内容")]))
    ctx.history.append(r1)
    ctx.action_report = ActionReport(recipe_id="r", steps=[],
                                     evidence=[_evidence("EV-07", "相同内容")])
    delta = ctx.build_evidence_delta()
    assert delta["evidence_updated"] is False
    assert delta["duplicate_evidence_refs"] == ["EV-07"]


def test_evidence_delta_new_content() -> None:
    ctx = _ctx(round_no=2)
    from openkb_eval.evolve.context import RoundRecord
    r1 = RoundRecord(round=1, attribution_status="x",
                     action_report=ActionReport(recipe_id="r", steps=[],
                                                evidence=[_evidence("EV-01", "旧内容")]))
    ctx.history.append(r1)
    ctx.action_report = ActionReport(recipe_id="r", steps=[],
                                     evidence=[_evidence("EV-02", "新内容")])
    delta = ctx.build_evidence_delta()
    assert delta["evidence_updated"] is True
    assert delta["new_evidence_refs"] == ["EV-02"]


def test_evidence_delta_incomparable() -> None:
    """内容无法可靠派生（summary/supports/locator 全空）→ 不计入新增/重复。"""
    ctx = _ctx(round_no=2)
    from openkb_eval.evolve.context import RoundRecord
    r1 = RoundRecord(round=1, attribution_status="x",
                     action_report=ActionReport(recipe_id="r", steps=[],
                                                evidence=[_evidence("EV-01", "有内容")]))
    ctx.history.append(r1)
    blank = EvidenceRef(evidence_id="EV-02", source=EvidenceSource.PROBE_RAW,
                        locator="", produced_by_step=1, summary="", supports="", is_mock=True)
    ctx.action_report = ActionReport(recipe_id="r", steps=[], evidence=[blank])
    delta = ctx.build_evidence_delta()
    assert delta["evidence_updated"] is False
    assert delta["incomparable_refs"] == ["EV-02"]
    assert evidence_content_digest(blank) is None


# 4. build_history_actions 跨轮视图 -------------------------------------------

def test_history_actions_spans_all_rounds() -> None:
    ctx = _ctx(round_no=3)
    from openkb_eval.evolve.context import RoundRecord
    ctx.history.extend([
        RoundRecord(round=1, attribution_status="x",
                    recipe=EvalRecipe(recipe_id="r1", incident_ref="INC-1", intent="i",
                                      steps=[RecipeStep(step_id=1, tool="probe.retrieve", params={"q": "a"},
                                                        purpose="p", expected_evidence="e", stop_condition="s")]),
                    action_report=ActionReport(recipe_id="r1", steps=[
                        StepResult(step_id=1, tool="probe.retrieve", status=StepStatus.OK, is_mock=True)])),
        RoundRecord(round=2, attribution_status="x",
                    recipe=EvalRecipe(recipe_id="r2", incident_ref="INC-1", intent="i",
                                      steps=[RecipeStep(step_id=1, tool="probe.audit", params={},
                                                        purpose="p", expected_evidence="e", stop_condition="s")]),
                    action_report=ActionReport(recipe_id="r2", steps=[
                        StepResult(step_id=1, tool="probe.audit", status=StepStatus.OK, is_mock=True)])),
    ])
    actions = ctx.build_history_actions()
    assert len(actions) == 2
    assert {a["round"] for a in actions} == {1, 2}
    assert all("action_key" in a and a["action_key"] for a in actions)


# 5. 无有效补查任务判定（Runner 裁决依据） -------------------------------------

def test_has_valid_check_free_text_false() -> None:
    import json as _json
    from openkb_eval.evolve.loop import _has_valid_check
    assert _has_valid_check(("模型服务恢复后重新归因",)) is False
    assert _has_valid_check(("用 probe.audit 复核抽取符合率",)) is False
    assert _has_valid_check((_json.dumps({"target": "", "expected_evidence": ""}),)) is False


def test_has_valid_check_structured_true() -> None:
    import json as _json
    from openkb_eval.evolve.loop import _has_valid_check
    assert _has_valid_check((_json.dumps({"check_id": "R1-CHK-01", "target": "查 X", "expected_evidence": "e"}),)) is True
