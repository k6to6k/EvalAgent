"""本地留痕：计划（含校验失败版本）与归因按运行 + 轮次可回读。"""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.agent_core.models import (
    Attribution,
    AttributionOutput,
    AttributionStatus,
    EvalRecipe,
    RootCauseClass,
)
from openkb_eval.evolve.artifacts import SqliteArtifactStore


def _recipe(recipe_id: str = "RCP-1") -> EvalRecipe:
    from openkb_eval.agent_core.models import RecipeStep

    return EvalRecipe(
        recipe_id=recipe_id,
        incident_ref="INC-1",
        intent="补测跨域召回",
        steps=[RecipeStep(
            step_id=1, tool="metric.run", params={"metric": "recall_cross_domain"},
            purpose="补测", expected_evidence="指标结果", stop_condition="拿到结果",
        )],
        rationale="召回下降",
    )


def _attribution() -> AttributionOutput:
    return AttributionOutput(
        attribution=Attribution(
            attribution_id="ATTR-1", incident_ref="INC-1",
            status=AttributionStatus.SUFFICIENT_EVIDENCE,
            root_cause_class=RootCauseClass.RETRIEVAL,
            hypothesis="索引配置不一致",
        )
    )


@pytest.fixture
def store(tmp_path: Path):
    s = SqliteArtifactStore(tmp_path / "run.sqlite")
    yield s
    s.close()


def test_recipe_keeps_failed_and_passed_versions(store):
    store.save_recipe("RUN-1", 1, _recipe("RCP-A"), ("缺少预算",))
    store.save_recipe("RUN-1", 1, _recipe("RCP-B"), ())
    rows = store.recipes("RUN-1")
    assert [(row["status"], row["payload"]["recipe_id"]) for row in rows] == [
        ("FAILED", "RCP-A"), ("PASSED", "RCP-B"),
    ]
    assert rows[0]["payload"]["validation_errors"] == ["缺少预算"]


def test_attribution_saved_per_round(store):
    store.save_attribution("RUN-1", 1, _attribution())
    store.save_attribution("RUN-1", 2, None)
    rows = store.attributions("RUN-1")
    assert len(rows) == 1
    assert rows[0]["round"] == 1
    assert rows[0]["payload"]["attribution"]["root_cause_class"] == "RETRIEVAL"


def test_same_status_is_idempotent(store):
    store.save_recipe("RUN-1", 1, _recipe("RCP-A"), ())
    store.save_recipe("RUN-1", 1, _recipe("RCP-A"), ())
    assert len(store.recipes("RUN-1")) == 1


def test_artifacts_are_scoped_by_run(store):
    store.save_recipe("RUN-1", 1, _recipe(), ())
    store.save_recipe("RUN-2", 1, _recipe(), ())
    assert len(store.recipes("RUN-1")) == 1 and len(store.recipes("RUN-2")) == 1
