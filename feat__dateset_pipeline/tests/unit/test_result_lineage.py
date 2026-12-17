"""Metadata completeness, major reset and judge/prompt comparability regressions."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from openkb_eval.datasets.numbering_preview import CURRENT
from openkb_eval.datasets.result_lineage import compare_results


def lineage() -> dict[str, Any]:
    return {
        "run_id": "RUN1",
        "metric_id": "M1-01",
        "metric_definition_version": "recall/v1",
        "numbering_scheme": CURRENT,
        "dataset_versions": {"QA-D1": "1.0.0"},
        "probe_versions": {"retrieve": "adapter/v1"},
        "sample_set_sha256": "a" * 64,
        "evaluation": {"k": 5},
        "judge": {"used": False},
        "evidence_reference": "local-fixture/result.json",
    }


def test_identical_metadata_can_be_compared() -> None:
    first = lineage()
    second = {**lineage(), "run_id": "RUN2"}
    result = compare_results({"baseline": first, "current": second})
    assert result["status"] == "comparable"
    assert result["direct_comparison_allowed"]


def test_major_change_breaks_trend() -> None:
    second = {**lineage(), "dataset_versions": {"QA-D1": "2.0.0"}}
    result = compare_results({"baseline": lineage(), "current": second})
    assert result["status"] == "baseline_reset_required"
    assert result["baseline_reset_required"]
    assert not result["direct_comparison_allowed"]


def test_minor_change_is_recorded_with_same_sample_set() -> None:
    result = compare_results(
        {"baseline": lineage(), "current": {**lineage(), "dataset_versions": {"QA-D1": "1.1.0"}}}
    )
    assert result["status"] == "comparable"
    assert result["version_changes"] == [
        {"field": "dataset_versions", "dataset": "QA-D1", "before": "1.0.0", "after": "1.1.0"}
    ]


@pytest.mark.parametrize("field", ["model_version", "prompt_version"])
def test_judge_and_prompt_change_blocks_direct_comparison(field: str) -> None:
    first = {
        **lineage(),
        "judge": {"used": True, "model_version": "judge/v1", "prompt_version": "prompt/v1"},
    }
    second = copy.deepcopy(first)
    second["judge"][field] = "updated/v2"
    result = compare_results({"baseline": first, "current": second})
    assert result["status"] == "incomparable"


@pytest.mark.parametrize(
    "change",
    [
        {"metric_id": "M1-02"},
        {"metric_definition_version": "recall/v2"},
        {"numbering_scheme": "legacy_gold"},
        {"evaluation": {"k": 10}},
        {"dataset_versions": {"QA-D2": "1.0.0"}},
        {"judge": {"used": True, "model_version": "judge/v1", "prompt_version": "prompt/v1"}},
    ],
)
def test_changed_measurement_context_is_detected(change: dict[str, Any]) -> None:
    result = compare_results({"baseline": lineage(), "current": {**lineage(), **change}})
    assert result["status"] == "incomparable"


@pytest.mark.parametrize(
    "change", [{"probe_versions": {"retrieve": "adapter/v2"}}, {"sample_set_sha256": "b" * 64}]
)
def test_changed_probe_or_samples_requests_review(change: dict[str, Any]) -> None:
    result = compare_results({"baseline": lineage(), "current": {**lineage(), **change}})
    assert result["status"] == "review_required"


@pytest.mark.parametrize(
    "field",
    [
        "run_id",
        "metric_id",
        "metric_definition_version",
        "numbering_scheme",
        "dataset_versions",
        "probe_versions",
        "sample_set_sha256",
        "evaluation",
        "judge",
        "evidence_reference",
    ],
)
def test_missing_metadata_is_reported(field: str) -> None:
    second = lineage()
    second.pop(field)
    result = compare_results({"baseline": lineage(), "current": second})
    assert result["status"] == "missing"
    assert not result["direct_comparison_allowed"]


def test_non_boolean_judge_flag_and_missing_prompt_are_detected() -> None:
    for judge, expected in (
        ({"used": "false"}, "failed"),
        ({"used": True, "model_version": "judge/v1"}, "missing"),
    ):
        assert (
            compare_results({"baseline": lineage(), "current": {**lineage(), "judge": judge}})[
                "status"
            ]
            == expected
        )


@pytest.mark.parametrize(
    "change",
    [
        {"dataset_versions": {"QA-D1": "01.0.0"}},
        {"dataset_versions": {"QA-D9": "1.0.0"}},
        {"probe_versions": {}},
        {"sample_set_sha256": "a"},
        {"evaluation": {"k": float("nan")}},
        {"evaluation": None},
    ],
)
def test_malformed_metadata_fails_instead_of_reporting_missing(change: dict[str, Any]) -> None:
    result = compare_results({"baseline": lineage(), "current": {**lineage(), **change}})
    assert result["status"] == "failed"
    assert result["problems"]["current"]
