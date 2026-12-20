"""归因 Prompt 与受控视图：结构、口径与固定字段回填。

本文件只验证「模型看到什么」，不验证模型的推理质量（那需要真实模型用例）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from openkb_eval.agent_core.models import (
    ActionReport,
    EvidenceRef,
    EvidenceSource,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    RecipeStep,
    StepResult,
    StepStatus,
    TriggerType,
)
from openkb_eval.evolve.stages.attribution import merge_skeleton
from openkb_eval.evolve.stages.attribution_prompt import (
    ATTRIBUTION_SYSTEM_PROMPT,
    ROOT_CAUSE_GUIDE,
    SUFFICIENCY_GUIDE,
    VALUE_SEMANTICS_NOTE,
    build_attribution_user_prompt,
    evidence_view,
    incident_view,
    step_view,
)


def _incident() -> Incident:
    return Incident(
        incident_id="INC-RUN-1",
        target_id="SYS-1",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        metric_ids=["recall_in_domain"],
        metric_window=[
            MetricWindowEntry(
                metric_id="recall_in_domain",
                dataset_version="QA-D1@v3.0.0",
                points=[
                    MetricPoint(period="2026-W44", value=0.82, sample_size=200, ci_lower=0.77,
                                ci_upper=0.86),
                    MetricPoint(period="2026-W45", value=0.61, sample_size=200, ci_lower=0.55,
                                ci_upper=0.67),
                ],
            )
        ],
        summary="两周下降 21pp",
        status=IncidentStatus.OPEN,
    )


def _action_report() -> ActionReport:
    return ActionReport(
        recipe_id="RCP-1",
        steps=[
            StepResult(step_id=1, tool="probe.retrieve", status=StepStatus.OK,
                       evidence_refs=["EV-01"], is_mock=True),
            StepResult(step_id=2, tool="metric.run", status=StepStatus.NOT_SUPPORTED,
                       error_code="1004", error_message="能力不支持", is_mock=True),
        ],
        evidence=[
            EvidenceRef(
                evidence_id="EV-01",
                source=EvidenceSource.PROBE_RAW,
                locator="retrieve|k=5",
                supports="检索结果仅命中 1 篇 gold",
                produced_by_step=1,
                summary="命中率下降",
                is_mock=True,
            )
        ],
        incomplete_reason="第 2 步能力不支持",
    )


def _packet(**kwargs: Any) -> str:
    return build_attribution_user_prompt(
        incident=_incident(), action_report=_action_report(), **kwargs
    )


def test_system_prompt_has_all_hard_constraints() -> None:
    """系统提示词必须写清：不调用工具、证据 ID 原样、事实与假设分离、四类根因、无提案允许。"""
    for phrase in ("不能调用任何工具", "evidence_id 原样抄写", "事实与假设",
                   "DATA / RETRIEVAL / EXTRACTION / CONFIG_PROMPT", "change_proposals 为空数组"):
        assert phrase in ATTRIBUTION_SYSTEM_PROMPT, f"系统提示词缺少：{phrase}"


def test_root_cause_guide_covers_exactly_four_classes() -> None:
    assert set(ROOT_CAUSE_GUIDE) == {"DATA", "RETRIEVAL", "EXTRACTION", "CONFIG_PROMPT"}
    assert all(ROOT_CAUSE_GUIDE.values()), "每类根因都必须有判定线索"


def test_sufficiency_guide_has_three_rules() -> None:
    assert len(SUFFICIENCY_GUIDE) == 3


def test_user_prompt_contains_all_required_sections() -> None:
    packet = _packet(change_log_summary="embedding 指纹已变更")
    for section in ("【Incident】", "【指标取值语义】", "【执行步骤】", "【证据】",
                    "【变更记录】", "【根因判定线索】", "【证据充分性判定】", "【输出要求】"):
        assert section in packet, f"缺少分块：{section}"


def test_value_semantics_distinguishes_na_from_zero() -> None:
    packet = _packet()
    assert VALUE_SEMANTICS_NOTE in packet
    assert "value=null 表示不可测" in packet and "value=0 表示真实算得 0" in packet
    assert "批次状态为 completed 时仍可能含 N/A 项" in packet


def test_incident_view_carries_ci_and_trace_fields() -> None:
    view = incident_view(_incident())
    point = view["metric_window"][0]["points"][0]
    assert point["ci_lower"] == 0.77 and point["ci_upper"] == 0.86
    assert view["metric_window"][0]["dataset_version"] == "QA-D1@v3.0.0"
    assert view["incident_id"] == "INC-RUN-1"


def test_step_view_exposes_status_and_error_code() -> None:
    views = [step_view(s) for s in _action_report().steps]
    assert views[1]["status"] == "NOT_SUPPORTED"
    assert views[1]["error_code"] == "1004"
    assert views[0]["evidence_refs"] == ["EV-01"]


def test_evidence_view_lists_only_existing_ids() -> None:
    views = evidence_view(_action_report())
    assert [v["evidence_id"] for v in views] == ["EV-01"]
    assert views[0]["produced_by_step"] == 1


def test_incomplete_reason_is_surfaced() -> None:
    """执行不完整必须在 Prompt 中出现，否则模型会把证据空洞当成"没发现问题"。"""
    packet = _packet()
    assert "【本次执行不完整】" in packet
    assert "第 2 步能力不支持" in packet


def test_skeleton_is_injected_and_overrides_model_output() -> None:
    skeleton = {"attribution_id": "ATTR-RUN-1", "incident_ref": "INC-RUN-1"}
    packet = _packet(attribution_skeleton=skeleton)
    assert "【固定字段】" in packet and "ATTR-RUN-1" in packet

    raw = {
        "attribution": {"attribution_id": "ATTR-MODEL-WROTE", "incident_ref": "INC-OTHER",
                        "hypothesis": "x"},
        "change_proposals": [],
    }
    merged = merge_skeleton(raw, skeleton)
    assert merged["attribution"]["attribution_id"] == "ATTR-RUN-1"
    assert merged["attribution"]["incident_ref"] == "INC-RUN-1"
    assert merged["attribution"]["hypothesis"] == "x", "模型给出的语义字段必须保留"
    # 原对象不被就地修改
    assert raw["attribution"]["attribution_id"] == "ATTR-MODEL-WROTE"


@pytest.mark.parametrize("raw", [None, [], {"attribution": "not-a-dict"}, {"change_proposals": []}])
def test_merge_skeleton_passes_through_non_attribution_payloads(raw: Any) -> None:
    """结构不符时不修补，交给 parse_attribution_output 报错。"""
    assert merge_skeleton(raw, {"attribution_id": "X"}) == raw


def test_history_section_rendered_only_when_present() -> None:
    assert "【诊断历史】" not in _packet()
    packet = _packet(history=[{"round": 1, "attribution_status": "INSUFFICIENT_EVIDENCE"}])
    assert "【诊断历史】" in packet


def test_planning_step_import_untouched() -> None:
    """归因视图不得复用规划视图：计划阶段不该看到 CI 与步骤状态。"""
    from openkb_eval.evolve.stages.planning_prompt import incident_view as planning_view

    planning_points = planning_view(_incident())["metric_window"][0]["points"][0]
    assert "ci_lower" not in planning_points
