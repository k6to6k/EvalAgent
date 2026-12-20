"""PlanValidator 9 项计划校验中「需外部目录」的 6 项（③~⑧）测试。

覆盖设计方案 v3.2 §3.5.1：

    ③ Probe 能力   —— 探针是否被被测系统声明支持
    ④ Dataset 引用 —— 数据集版本是否存在
    ⑤ Metric 契约  —— 指标是否可测、触发级别是否合法
    ⑥ 范围一致性   —— 参数中的 target_id / system_id 是否与任务一致
    ⑦ 注入配对     —— inject 是否伴随 rollback（PL-07 / §4.6）
    ⑧ 预算上限     —— 采样规模与工具调用次数

**兼容性前提**：catalog / 上限参数默认全部为 ``None``，此时跳过对应校验，
行为与补齐前完全一致（既有用例见 ``test_planning_real_llm.py``）。
"""

from __future__ import annotations

import pytest

from openkb_eval.agent_core.errors import LLMBudgetExceeded
from openkb_eval.agent_core.models import EvalRecipe, RecipeStep, DatasetRef, SamplingIntent
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.catalog import static_catalog
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.validator import PlanValidator
from openkb_eval.evolve.tools.mock_tools import build_mock_registry

INCIDENT_ID = "INC-TEST-001"
TARGET_ID = "SYS-TEST"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _registry() -> ToolRegistry:
    registry, _ = build_mock_registry({})
    return registry


def _step(
    step_id: int = 1,
    tool: str = "probe.audit",
    params: dict | None = None,
) -> RecipeStep:
    return RecipeStep(
        step_id=step_id,
        tool=tool,
        params=params if params is not None else {"scopes": ["changelog"]},
        purpose="p",
        expected_evidence="e",
        stop_condition="s",
    )


def _recipe(
    steps: list[RecipeStep] | None = None,
    dataset_refs: list[DatasetRef] | None = None,
    sample_size: int | None = None,
) -> EvalRecipe:
    return EvalRecipe(
        recipe_id="RCP-1",
        incident_ref=INCIDENT_ID,
        intent="i",
        steps=steps or [_step()],
        dataset_refs=dataset_refs or [],
        sampling_intent=SamplingIntent(sample_size=sample_size),
    )


def _validator(**kwargs) -> PlanValidator:
    return PlanValidator(_registry(), allowed_incident_ref=INCIDENT_ID, **kwargs)


def _budget() -> BudgetLedger:
    return BudgetLedger(llm_call_limit=10)


# ---------------------------------------------------------------------------
# ③ Probe 能力
# ---------------------------------------------------------------------------


def test_supported_probe_passes() -> None:
    """探针在 capability 清单内 → 通过。"""
    catalog = static_catalog(probes=["audit", "retrieve"])
    outcome = _validator(probe_catalog=catalog).validate(_recipe(), _budget())
    assert outcome.ok, outcome.errors


def test_unsupported_probe_is_rejected() -> None:
    """探针不在 capability 清单内 → 拒绝，且给出可修正提示。"""
    catalog = static_catalog(probes=["retrieve"])
    recipe = _recipe(steps=[_step(tool="probe.audit")])
    outcome = _validator(probe_catalog=catalog).validate(recipe, _budget())
    assert not outcome.ok
    assert any("未被被测系统声明支持" in e for e in outcome.errors)
    assert any("移除或替换不支持的探针" in c for c in outcome.corrections)


def test_probe_check_skipped_without_catalog() -> None:
    """不注入 probe_catalog → 跳过该校验（兼容性）。"""
    recipe = _recipe(steps=[_step(tool="probe.audit")])
    outcome = _validator().validate(recipe, _budget())
    assert outcome.ok, outcome.errors


# ---------------------------------------------------------------------------
# ④ Dataset 引用
# ---------------------------------------------------------------------------


def test_existing_dataset_version_passes() -> None:
    catalog = static_catalog(datasets={"QA-D2": ["v2.4.0"]})
    recipe = _recipe(dataset_refs=[DatasetRef(dataset_id="QA-D2", dataset_version="v2.4.0")])
    outcome = _validator(dataset_catalog=catalog).validate(recipe, _budget())
    assert outcome.ok, outcome.errors


def test_missing_dataset_version_is_rejected_with_candidates() -> None:
    """版本不存在 → 拒绝，并在 corrections 里列出可用版本。"""
    catalog = static_catalog(datasets={"QA-D2": ["v2.3.0", "v2.4.0"]})
    recipe = _recipe(dataset_refs=[DatasetRef(dataset_id="QA-D2", dataset_version="v9.9")])
    outcome = _validator(dataset_catalog=catalog).validate(recipe, _budget())
    assert not outcome.ok
    assert any("不存在" in e for e in outcome.errors)
    assert any("v2.4.0" in c for c in outcome.corrections)


def test_empty_dataset_refs_passes() -> None:
    catalog = static_catalog(datasets={"QA-D2": ["v2.4.0"]})
    outcome = _validator(dataset_catalog=catalog).validate(_recipe(), _budget())
    assert outcome.ok, outcome.errors


# ---------------------------------------------------------------------------
# ⑤ Metric 契约
# ---------------------------------------------------------------------------


def test_available_metric_passes() -> None:
    catalog = static_catalog(metrics={"recall_cross_domain": ["T2", "T3"]})
    # metric.run 的 Spec 只接受 metric_id / dataset_version（无 trigger_level）
    recipe = _recipe(
        steps=[_step(tool="metric.run", params={"metric_id": "recall_cross_domain"})]
    )
    outcome = _validator(metric_catalog=catalog).validate(recipe, _budget())
    assert outcome.ok, outcome.errors


def test_unavailable_metric_is_rejected() -> None:
    catalog = static_catalog(metrics={"recall_in_domain": ["T2"]})
    recipe = _recipe(steps=[_step(tool="metric.run", params={"metric_id": "M9-99"})])
    outcome = _validator(metric_catalog=catalog).validate(recipe, _budget())
    assert not outcome.ok
    assert any("不在本轮可用指标清单" in e for e in outcome.errors)


def test_unknown_metric_is_rejected_before_level_check() -> None:
    """指标不存在 → 先报「不在可用指标清单」，不再继续校验级别。

    注：当前 ``metric.run`` / ``metric.read_waterline`` 的 Spec 均不含 ``trigger_level``，
    因此「级别不支持」分支在真实计划里暂时走不到（参数 Schema 会先拦截）。
    该分支保留为**预备逻辑**：等 B 确认 trigger_level 的归属字段后启用。
    """
    catalog = static_catalog(metrics={"recall_cross_domain": ["T2", "T3"]})
    recipe = _recipe(steps=[_step(tool="metric.run", params={"metric_id": "M9-99"})])
    outcome = _validator(metric_catalog=catalog).validate(recipe, _budget())
    assert not outcome.ok
    assert any("不在本轮可用指标清单" in e for e in outcome.errors)


# ---------------------------------------------------------------------------
# ⑥ 范围一致性
# ---------------------------------------------------------------------------


def test_matching_target_id_passes() -> None:
    recipe = _recipe(
        steps=[_step(tool="metric.read_waterline", params={"metric_id": "recall_cross_domain", "system_id": TARGET_ID})]
    )
    outcome = _validator(allowed_target_id=TARGET_ID).validate(recipe, _budget())
    assert outcome.ok, outcome.errors


def test_mismatched_target_id_is_rejected() -> None:
    recipe = _recipe(
        steps=[_step(tool="metric.read_waterline", params={"metric_id": "recall_cross_domain", "system_id": "OTHER"})]
    )
    outcome = _validator(allowed_target_id=TARGET_ID).validate(recipe, _budget())
    assert not outcome.ok
    assert any("与本次任务范围" in e for e in outcome.errors)


# ---------------------------------------------------------------------------
# ⑦ 注入配对
# ---------------------------------------------------------------------------


def test_inject_without_rollback_is_rejected() -> None:
    """有 inject 无 rollback → 拒绝（PL-07）。"""
    recipe = _recipe(
        steps=[
            _step(1, "probe.audit"),
            _step(2, "probe.inject", {"docs": [], "label": "x", "auth_token": "t"}),
        ]
    )
    outcome = _validator().validate(recipe, _budget())
    assert not outcome.ok
    assert any("缺少配套的 probe.rollback" in e for e in outcome.errors)


def test_inject_with_rollback_passes_pairing_check() -> None:
    """inject + rollback 成对 → 不报「缺少配对」（但仍因未授权被拒，见既有用例）。"""
    recipe = _recipe(
        steps=[
            _step(1, "probe.inject", {"docs": [], "label": "x", "auth_token": "t"}),
            _step(2, "probe.rollback", {"cleanup_token": "c"}),
        ]
    )
    outcome = _validator().validate(recipe, _budget())
    # 授权未实现，仍会因「未获操作授权」被拒；此处只断言「不报缺少配对」
    assert not any("缺少配套的 probe.rollback" in e for e in outcome.errors)


# ---------------------------------------------------------------------------
# ⑧ 预算上限
# ---------------------------------------------------------------------------


def test_sample_size_over_limit_is_rejected() -> None:
    recipe = _recipe(sample_size=500)
    outcome = _validator(max_sample_size=200).validate(recipe, _budget())
    assert not outcome.ok
    assert any("超过本轮上限 200" in e for e in outcome.errors)


def test_probe_call_count_over_limit_is_rejected() -> None:
    recipe = _recipe(
        steps=[
            _step(1, "probe.audit"),
            _step(2, "probe.retrieve", {"query": "q"}),
            _step(3, "probe.audit"),
        ]
    )
    outcome = _validator(max_probe_calls=2).validate(recipe, _budget())
    assert not outcome.ok
    assert any("超过本轮上限 2" in e for e in outcome.errors)


# ---------------------------------------------------------------------------
# 兼容性回归：不注入任何目录/上限时，行为与补齐前一致
#
# 唯一例外是 Dataset 引用：B 侧（qjh）在合流时补了「引用数据集必须有目录证明」
# 的规则（设计方案 §3.5.1 第 ④ 项），因此「引用了数据集但没有任何目录」现在
# 必须被拒绝。下面拆成两条用例分别锁定这两种口径。
# ---------------------------------------------------------------------------


def test_no_catalogs_keeps_previous_behaviour() -> None:
    """不注入任何新参数 → 不引用数据集的合法计划仍通过。"""
    recipe = _recipe(
        steps=[_step(tool="probe.audit")],
        dataset_refs=[],
        sample_size=999,
    )
    outcome = _validator().validate(recipe, _budget())
    assert outcome.ok, outcome.errors


def test_dataset_refs_require_catalog_proof() -> None:
    """引用了数据集却没有任何目录证明 → 必须拒绝（不得由规划自行发起 dataset.list）。"""
    recipe = _recipe(
        steps=[_step(tool="probe.audit")],
        dataset_refs=[DatasetRef(dataset_id="QA-D2", dataset_version="v2.4.0")],
        sample_size=999,
    )
    outcome = _validator().validate(recipe, _budget())
    assert not outcome.ok
    assert any("缺少已获取的 Dataset 目录快照" in err for err in outcome.errors)


def test_budget_exhausted_still_rejected() -> None:
    """预算耗尽的既有行为保持不变。"""
    budget = BudgetLedger(llm_call_limit=1)
    budget.consume_llm_call()
    outcome = _validator().validate(_recipe(), budget)
    assert not outcome.ok
    assert any("预算已耗尽" in e for e in outcome.errors)
