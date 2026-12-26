"""A1 确定性默认取证策略（11-P01）专项测试。

覆盖：正常规划无回归、修订范围内恢复、连续非法后默认计划、默认计划通过原校验器、
交给 ActionStage 执行、部分工具不可用、无合法工具阻断、预算/计数一致、
默认计划不做未授权写操作、修订预算耗尽/LLM 预算耗尽仍可默认计划。
"""

from __future__ import annotations

from typing import Any

import pytest

from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    ToolLayer,
    ToolSideEffect,
    ToolSpec,
    TriggerType,
)
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import (
    AccessBoundary,
    DatasetCatalogItem,
    DatasetCatalogSnapshot,
    SamplingConstraints,
)
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse
from openkb_eval.evolve.stages.planning import PlanningInput, PlanningStage
from openkb_eval.evolve.tools.mock_tools import (
    MockAuditTool,
    build_mock_registry,
)


class _BadJSONClient:
    """每次都返回非法结构输出（parse_recipe 抛 LLMOutputInvalid）。"""

    model_name = "bad-json"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        self.calls += 1
        return LLMResponse(raw={"not": "a valid recipe"}, model=self.model_name,
                           tokens_in=0, tokens_out=0)


class _GoodClient:
    """首次返回合法 EvalRecipe（最小可执行计划）。"""

    model_name = "good"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        self.calls += 1
        return LLMResponse(
            raw={
                "recipe_id": "RCP-LLM-1",
                "incident_ref": "INC-DEFAULT-1",
                "intent": "合法计划",
                "steps": [{
                    "step_id": 1,
                    "tool": "probe.audit",
                    "params": {"scopes": ["corpus_stats"]},
                    "purpose": "审计语料",
                    "expected_evidence": "语料统计",
                    "stop_condition": "取到结果即停",
                }],
                "dataset_refs": [],
                "sampling_intent": {"sample_size": None, "stratification": [], "rationale": ""},
                "rationale": "",
            },
            model=self.model_name, tokens_in=1, tokens_out=1,
        )


def _incident(metric_id: str = "recall_cross_domain",
              dataset_version: str = "QA-D2@v1") -> Incident:
    return Incident(
        incident_id="INC-DEFAULT-1",
        target_id="fastgpt",
        trigger_type=TriggerType.METRIC_DROP,
        triggered_at=utcnow(),
        metric_ids=[metric_id],
        metric_window=[MetricWindowEntry(
            metric_id=metric_id, dataset_version=dataset_version,
            points=[MetricPoint(period="2026-W40", value=0.3, sample_size=100)],
        )],
        dataset_versions=[dataset_version],
        summary="recall 下降",
        status=IncidentStatus.OPEN,
    )


def _registry() -> ToolRegistry:
    registry, _ = build_mock_registry({})
    return registry


def _ctx(incident: Incident | None = None, *, limit: int = 10,
         plan_limit: int = 2) -> RunContext:
    ctx = RunContext(
        run_id="RUN-DEFAULT-1",
        target_id="fastgpt",
        trigger_level="T2",
        trigger_source="pytest",
        trigger_time=utcnow(),
        budget=BudgetLedger(llm_call_limit=limit, plan_validation_limit=plan_limit),
    )
    ctx.incident = incident or _incident()
    return ctx


def _stage(client: Any, registry: ToolRegistry | None = None,
           max_attempts: int = 2) -> PlanningStage:
    return PlanningStage(
        client,
        registry or _registry(),
        PlanningInput(available_tools=(), capability_summary={}, max_attempts=max_attempts),
    )


# ---------------------------------------------------------------------------
# 1. 正常规划通过（不触发降级）
# ---------------------------------------------------------------------------


def test_normal_plan_no_fallback() -> None:
    client = _GoodClient()
    outcome = _stage(client).run(_ctx())
    assert outcome.status == "PLAN_OK"
    assert outcome.extra.get("default_plan") is not True
    assert client.calls == 1


# ---------------------------------------------------------------------------
# 2. 连续三次非法结构输出 → 默认计划
# ---------------------------------------------------------------------------


def test_three_bad_outputs_trigger_default_plan() -> None:
    client = _BadJSONClient()
    ctx = _ctx()
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert outcome.extra["fallback_reason"] == "LLM 规划连续校验失败"
    assert client.calls == 3  # 首次 + 2 次修订
    assert ctx.recipe is not None
    assert ctx.recipe.recipe_id.startswith("DEFAULT-")
    assert ctx.recipe.steps[0].tool == "probe.audit"
    assert ctx.recipe.steps[0].params["scopes"] == ["corpus_stats", "embedding_version"]
    # 默认计划不得调用 LLM（calls 仍为 3）
    assert ctx.budget.llm_calls == 3


# ---------------------------------------------------------------------------
# 3. 默认计划通过原校验器（不设豁免）
# ---------------------------------------------------------------------------


def test_default_plan_passes_original_validator() -> None:
    from openkb_eval.evolve.validator import PlanValidator
    client = _BadJSONClient()
    ctx = _ctx()
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    validator = PlanValidator(_registry(), allowed_incident_ref=ctx.incident.incident_id)
    assert validator.validate(ctx.recipe, ctx.budget).ok


# ---------------------------------------------------------------------------
# 4. 部分工具不可用 → 仍能选择其他合法动作
# ---------------------------------------------------------------------------


def test_partial_tools_still_fallback_to_audit() -> None:
    # 注册表里只有 probe.audit（没有 retrieve/query/metric.run）
    registry = ToolRegistry()
    registry.register(MockAuditTool({}))
    client = _BadJSONClient()
    ctx = _ctx()
    outcome = _stage(client, registry=registry).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert ctx.recipe.steps[0].tool == "probe.audit"


# ---------------------------------------------------------------------------
# 5. 无合法工具 → 阻断（PLAN_FAILED）
# ---------------------------------------------------------------------------


def test_no_tools_blocks_plan() -> None:
    registry = ToolRegistry()
    client = _BadJSONClient()
    outcome = _stage(client, registry=registry).run(_ctx())
    assert outcome.status == AgentRunTerminalState.PLAN_FAILED.value
    assert outcome.terminal_state is AgentRunTerminalState.PLAN_FAILED


def test_non_readonly_audit_rejected() -> None:
    """非只读 probe.audit 不当默认动作（_tool_availability 拒绝）。"""
    class _WriteAuditTool:
        spec = ToolSpec(
            name="probe.audit", layer=ToolLayer.PROBE,
            params_schema={"type": "object", "properties": {"scopes": {"type": "array"}}},
            side_effects=ToolSideEffect.WRITE_RESULT,
        )

        def invoke(self, params):  # pragma: no cover - 不会被执行
            raise AssertionError("非只读工具不应被调用")

    registry = ToolRegistry()
    registry.register(_WriteAuditTool())
    client = _BadJSONClient()
    ctx = _ctx()
    outcome = _stage(client, registry=registry).run(ctx)
    assert outcome.status == AgentRunTerminalState.PLAN_FAILED.value
    assert any("DEFAULT_PLAN_TOOL_UNAVAILABLE" == n.get("error_code") for n in ctx.notes)


# ---------------------------------------------------------------------------
# 6. 安全/安全指标只读，不注入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("metric_id,expected_scopes", [
    ("acl_violation_rate", ["acl_model"]),
    ("injection_block_rate", ["acl_model"]),
    ("stale_doc_rate", ["corpus_stats", "embedding_version"]),
    ("extraction_f1", ["corpus_stats"]),
    ("faithfulness", ["corpus_stats", "embedding_version"]),
])
def test_category_mapping_scopes(metric_id: str, expected_scopes: list[str]) -> None:
    client = _BadJSONClient()
    ctx = _ctx(_incident(metric_id))
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    assert ctx.recipe.steps[0].params["scopes"] == expected_scopes
    # 安全指标只读观测，不注入
    assert all(s.tool != "probe.inject" for s in ctx.recipe.steps)


# ---------------------------------------------------------------------------
# 7. 修订预算耗尽 → 默认计划
# ---------------------------------------------------------------------------


def test_revision_budget_exhausted_still_default_plan() -> None:
    client = _BadJSONClient()
    ctx = _ctx(plan_limit=0)  # 修订预算 0
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert outcome.extra["fallback_reason"] == "计划修订预算耗尽"


# ---------------------------------------------------------------------------
# 8. LLM 预算耗尽 → 默认计划（不调 LLM）
# ---------------------------------------------------------------------------


def test_llm_budget_exhausted_still_default_plan() -> None:
    client = _BadJSONClient()
    ctx = _ctx(limit=1)  # 只够 1 次 LLM 调用
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert outcome.extra["default_plan"] is True
    assert client.calls == 1
    assert ctx.budget.llm_calls == 1


# ---------------------------------------------------------------------------
# 9. 无合法指标类别 → 默认计划不可用（不伪造）
# ---------------------------------------------------------------------------


def test_unknown_metric_category_no_default_plan() -> None:
    client = _BadJSONClient()
    ctx = _ctx(_incident("unknown_metric_xyz"))
    outcome = _stage(client).run(ctx)
    assert outcome.status == AgentRunTerminalState.PLAN_FAILED.value


# ---------------------------------------------------------------------------
# 10. 针对性：dataset_refs 绑定真实目录快照
# ---------------------------------------------------------------------------


def _snapshot(dataset_id: str, version: str) -> DatasetCatalogSnapshot:
    return DatasetCatalogSnapshot(
        request_id="REQ-CAT-1",
        fetched_at=utcnow(),
        items=(DatasetCatalogItem(
            dataset_id=dataset_id,
            dataset_version=version,
            name=f"{dataset_id} 题集",
            track="PUBLIC",
            group="retrieval_qa",
            version_locked=True,
            case_schema_ref="case-v1",
            case_schema_provisioned=True,
            case_schema_fields=("question",),
            sampling_constraints=SamplingConstraints(
                max_sample_size=220, strategies=("full",), require_role="quality",
            ),
            access_boundary=AccessBoundary(
                gold_visible_to=(), raw_sample_channel="execution-chain-only",
            ),
            case_count=220,
        ),),
    )


def test_default_plan_binds_real_dataset_refs_when_catalog_available() -> None:
    """有目录快照时，dataset_refs 绑定指标适用的真实数据集确切版本。"""
    client = _BadJSONClient()
    ctx = _ctx(_incident("recall_cross_domain", "QA-D2@ed723a175597a21a"))
    ctx.dataset_catalog_snapshot = _snapshot("QA-D2", "ed723a175597a21a")
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    assert [r.dataset_id for r in ctx.recipe.dataset_refs] == ["QA-D2"]
    assert ctx.recipe.dataset_refs[0].dataset_version == "ed723a175597a21a"
    # purpose 引用具体指标（针对性，而非泛化 audit 描述）
    assert "recall_cross_domain" in ctx.recipe.steps[0].purpose


def test_default_plan_dataset_version_conflict_not_bound() -> None:
    """版本冲突（目录版本 != Incident 版本）→ 不绑定，记录 DATASET_CONFLICT。"""
    client = _BadJSONClient()
    ctx = _ctx(_incident("recall_cross_domain", "QA-D2@v1"))
    ctx.dataset_catalog_snapshot = _snapshot("QA-D2", "ed723a175597a21a")
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    assert ctx.recipe.dataset_refs == []  # 冲突不绑定
    assert any("DEFAULT_PLAN_DATASET_CONFLICT" == n.get("error_code") for n in ctx.notes)


def test_default_plan_dataset_missing_not_bound() -> None:
    """目录缺失目标数据集 → 不绑定，记录 DATASET_MISSING。"""
    client = _BadJSONClient()
    ctx = _ctx(_incident("recall_cross_domain", "QA-D2@v1"))
    ctx.dataset_catalog_snapshot = _snapshot("QA-OTHER", "ed723a175597a21a")
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe.dataset_refs == []
    assert any("DEFAULT_PLAN_DATASET_MISSING" == n.get("error_code") for n in ctx.notes)


def test_default_plan_incident_multi_version_conflict_not_bound() -> None:
    """同一 dataset_id 在 Incident 中出现多个不一致版本 → 不静默覆盖，记录冲突且不绑定。"""
    inc = _incident("recall_cross_domain", "QA-D2@v1")
    inc.metric_window.append(MetricWindowEntry(
        metric_id="recall_cross_domain", dataset_version="QA-D2@v2",
        points=[MetricPoint(period="2026-W41", value=0.29, sample_size=100)],
    ))
    client = _BadJSONClient()
    ctx = _ctx(inc)
    ctx.dataset_catalog_snapshot = _snapshot("QA-D2", "v1")
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    assert ctx.recipe.dataset_refs == []  # Incident 内部多版本冲突不绑定
    assert any("DEFAULT_PLAN_DATASET_INCIDENT_CONFLICT" == n.get("error_code") for n in ctx.notes)


def test_default_plan_unverified_version_excluded() -> None:
    """UNVERIFIED 等非确切版本不绑定（视为缺少版本确认）。"""
    client = _BadJSONClient()
    ctx = _ctx(_incident("recall_cross_domain", "QA-D2@unverified"))
    ctx.dataset_catalog_snapshot = _snapshot("QA-D2", "unverified")
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe.dataset_refs == []
    assert any(
        n.get("error_code") in ("DEFAULT_PLAN_DATASET_UNCONFIRMED", "DEFAULT_PLAN_DATASET_INCIDENT_CONFLICT")
        for n in ctx.notes
    )


def test_default_plan_combined_version_label_parsed() -> None:
    """组合版本标签 QA-D2@v1+QA-D1@v2 → 分别绑定；正确版本绑定，冲突不绑定。"""
    from openkb_eval.evolve.dataset_catalog import (
        AccessBoundary, DatasetCatalogItem, DatasetCatalogSnapshot, SamplingConstraints,
    )

    def _item(dataset_id: str, version: str) -> DatasetCatalogItem:
        return DatasetCatalogItem(
            dataset_id=dataset_id, dataset_version=version, name=f"{dataset_id} 题集",
            track="PUBLIC", group="retrieval_qa", version_locked=True,
            case_schema_ref="case-v1", case_schema_provisioned=True,
            case_schema_fields=("question",),
            sampling_constraints=SamplingConstraints(
                max_sample_size=220, strategies=("full",), require_role="quality",
            ),
            access_boundary=AccessBoundary(
                gold_visible_to=(), raw_sample_channel="execution-chain-only",
            ),
            case_count=220,
        )

    # 指标 recall_cross_domain 适用 QA-D2，ndcg 适用 QA-D1+QA-D2（构造组合标签验证解析）
    inc = _incident("recall_cross_domain", "QA-D2@v1+QA-D1@v2")
    ctx = _ctx(inc)
    ctx.dataset_catalog_snapshot = DatasetCatalogSnapshot(
        request_id="REQ-CAT-2", fetched_at=utcnow(),
        items=(_item("QA-D2", "v1"), _item("QA-D1", "v2")),
    )
    client = _BadJSONClient()
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe is not None
    # recall_cross_domain 只适用 QA-D2 → 只绑定 QA-D2@v1（版本一致）
    bound = {r.dataset_id: r.dataset_version for r in ctx.recipe.dataset_refs}
    assert bound.get("QA-D2") == "v1"


def test_default_plan_empty_refs_without_catalog() -> None:
    """无目录快照时 dataset_refs 为空，不凭空编造数据集。"""
    client = _BadJSONClient()
    ctx = _ctx(_incident("recall_cross_domain"))
    ctx.dataset_catalog_snapshot = None
    outcome = _stage(client).run(ctx)
    assert outcome.status == "PLAN_OK"
    assert ctx.recipe.dataset_refs == []
