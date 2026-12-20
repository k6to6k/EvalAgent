"""公共数据结构契约测试。

先冻结「两人共用的数据形状」：字段名、枚举值、必填约束一旦被改动，本测试必须先失败，
以此避免后续阶段各自扩展 schema（v3.0 §7.1「状态值及字段类型不得在各章节另行扩展」）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from openkb_eval.agent_core.models import (
    AgentRunLog,
    AgentRunTerminalState,
    Attribution,
    AttributionStatus,
    ChangeContent,
    ChangeProposal,
    EvalRecipe,
    Executor,
    Incident,
    PerceptionOutcome,
    ProposalStatus,
    ProposalType,
    RecipeStep,
    RiskLevel,
    RollbackStatus,
    RootCauseClass,
    StageName,
    StageRecord,
    StepStatus,
    TriggerInfo,
    TriggerLevel,
    TriggerType,
)


def test_terminal_states_match_design_v3() -> None:
    """v3.0 §8.1.8：八个终态，不得合并为泛化的「失败」。"""
    assert {s.value for s in AgentRunTerminalState} == {
        "COMPLETED",
        "NO_INCIDENT",
        "PLAN_FAILED",
        "NOT_SUPPORTED",
        "EXEC_FAILED",
        "INSUFFICIENT_EVIDENCE",
        "BUDGET_EXCEEDED",
        "ABORTED",
    }


def test_perception_outcome_is_exactly_seven() -> None:
    """v3.2 §8.1.9：感知结果七值，含 ``INPUT_INVALID``，不得缩减。

    这条是合流 qjh（B 的感知阶段）时的**保险**：B 实现的也是七值，
    若合并时误删任一值，本测试立即失败。
    """
    assert {v.value for v in PerceptionOutcome} == {
        "INCIDENT",
        "NO_INCIDENT",
        "COMPARISON_INVALID",
        "INSUFFICIENT_SAMPLE",
        "RESULT_NOT_READY",
        "RULE_CONFIG_ERROR",
        "INPUT_INVALID",
    }


def test_step_status_is_exactly_six() -> None:
    """v3.2 §4.4：单步执行六值，含 ``SKIPPED_BY_BUDGET``（不同于「失败」）。"""
    assert {v.value for v in StepStatus} == {
        "OK",
        "NOT_SUPPORTED",
        "NEGOTIATION_FAILED",
        "FAILED",
        "UNCERTAIN",
        "SKIPPED_BY_BUDGET",
    }


def test_root_cause_classes_are_exactly_four() -> None:
    """v3.0 §8.1.3：只有四类根因，不增加第五种「未知」。"""
    assert {c.value for c in RootCauseClass} == {
        "DATA",
        "RETRIEVAL",
        "EXTRACTION",
        "CONFIG_PROMPT",
    }


def test_proposal_status_and_rollback_status_are_separate() -> None:
    """v3.0 §6.4：回滚不得覆盖提案主状态，二者必须继续分开。"""
    assert "ROLLED_BACK" not in {s.value for s in ProposalStatus}
    assert {s.value for s in RollbackStatus} == {
        "NOT_REQUIRED",
        "PENDING",
        "IN_PROGRESS",
        "SUCCEEDED",
        "FAILED",
    }


def test_attribution_requires_proposed_checks_when_further_probe() -> None:
    """v3.0 §8.1.3：``needs_further_probe=true`` 时必须给出可验证补查目标。"""
    with pytest.raises(ValidationError):
        Attribution(
            attribution_id="A1",
            incident_ref="I1",
            status=AttributionStatus.INSUFFICIENT_EVIDENCE,
            hypothesis="缺少检索证据",
            needs_further_probe=True,
            proposed_checks=[],
        )


def test_recipe_rejects_duplicate_step_ids() -> None:
    """v3.0 §8.1.2：steps[].step_id 必须唯一。"""
    with pytest.raises(ValidationError):
        EvalRecipe(
            recipe_id="R1",
            incident_ref="I1",
            intent="i",
            steps=[
                RecipeStep(
                    step_id=1,
                    tool="probe.audit",
                    params={"scopes": ["changelog"]},
                    purpose="p",
                    expected_evidence="e",
                    stop_condition="s",
                )
            ]
            * 2,
        )


def test_proposal_four_required_fields_are_enforced() -> None:
    """v3.0 §8.1.5 / §6.3.1：change_content / rationale / expected_gain / rollback_plan 必备。"""
    with pytest.raises(ValidationError):
        ChangeProposal(
            proposal_id="P1",
            incident_ref="I1",
            attribution_ref="A1",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component="c",
            change_content=ChangeContent(before={}, after={}),
            rationale="",
            evidence_chain=["EV-01"],
            expected_gain="g",
            rollback_plan="r",
            risk_level=RiskLevel.LOW,
        )


def test_models_forbid_unknown_fields() -> None:
    """字段扩展必须先改契约，不允许各阶段偷偷加字段。"""
    with pytest.raises(ValidationError):
        Incident(
            incident_id="I1",
            target_id="T1",
            trigger_type=TriggerType.MANUAL,
            triggered_at=datetime(2026, 10, 26, tzinfo=timezone.utc),
            summary="s",
            unexpected_field=1,  # type: ignore[call-arg]
        )


def test_run_log_roundtrip() -> None:
    """跨阶段 / 跨存储的序列化保真：JSON 往返后字段不丢。"""
    log = AgentRunLog(
        run_id="RUN-1",
        trigger=TriggerInfo(
            level=TriggerLevel.T2,
            source="test",
            timestamp=datetime(2026, 10, 26, tzinfo=timezone.utc),
        ),
        stages=[
            StageRecord(
                stage=StageName.PERCEIVING,
                executor=Executor.DETERMINISTIC,
                status="INCIDENT",
                started_at=datetime(2026, 10, 26, tzinfo=timezone.utc),
                ended_at=datetime(2026, 10, 26, 0, 0, 1, tzinfo=timezone.utc),
            )
        ],
        terminal_state=AgentRunTerminalState.COMPLETED,
        completed_scope="PERCEIVING",
        rules_version="0.1-example",
    )
    # 落库/回读走 JSON：验证序列化保真
    restored = AgentRunLog.model_validate_json(log.model_dump_json())
    assert restored.model_dump() == log.model_dump()
