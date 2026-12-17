"""Regression cases for cyclic SEC numbering and historical identifiers."""

from __future__ import annotations

import copy
import hashlib

import pytest

from openkb_eval.datasets.numbering_preview import (
    CURRENT,
    LEGACY,
    current_dataset,
    current_identifier,
    preview_numbering,
)


def row(dataset: str, *, number: str = "0001", fingerprint: str = "a" * 64) -> dict[str, object]:
    return {"dataset": dataset, "unit_id": f"{dataset}-{number}", "content_sha256": fingerprint}


@pytest.mark.parametrize(
    "source,target",
    [
        ("SEC-D1", "SEC-D4"),
        ("SEC-D2", "SEC-D2"),
        ("SEC-D3", "SEC-D1"),
        ("SEC-D4", "SEC-D3"),
        ("SEC-D5", "SEC-D5"),
        ("QA-D1", "QA-D1"),
        ("QA-D4C", "QA-D4C"),
    ],
)
def test_old_to_current_mapping(source: str, target: str) -> None:
    assert current_dataset(source, LEGACY) == target
    assert current_identifier(f"{source}-0042", LEGACY, formal=True) == f"{target}-0042"


def test_cycle_is_converted_once() -> None:
    payload = {
        "source_scheme": LEGACY,
        "records": [row("SEC-D1"), row("SEC-D3"), row("SEC-D4")],
        "quotas": {"SEC-D1": 100, "SEC-D3": 50, "SEC-D4": 200},
    }
    before = copy.deepcopy(payload)
    result = preview_numbering(payload)
    assert result["status"] == "passed"
    assert [item["identifiers"][0]["target"] for item in result["records"]] == [
        "SEC-D4-0001",
        "SEC-D1-0001",
        "SEC-D3-0001",
    ]
    assert result["proposed_quotas"] == {"SEC-D4": 100, "SEC-D1": 50, "SEC-D3": 200}
    assert payload == before


def test_current_scheme_is_identity() -> None:
    result = preview_numbering(
        {"source_scheme": CURRENT, "records": [row("SEC-D1"), row("SEC-D3"), row("SEC-D4")]}
    )
    assert result["status"] == "passed"
    assert not result["requires_revalidation"]


def test_scheme_is_required() -> None:
    result = preview_numbering({"records": [row("SEC-D1")]})
    assert result["status"] == "failed"
    assert "显式" in result["issues"][0]["detail"]


def test_explicit_mixed_schemes_reveal_target_collision() -> None:
    result = preview_numbering(
        {
            "records": [
                {**row("SEC-D1"), "numbering_scheme": LEGACY},
                {**row("SEC-D4"), "numbering_scheme": CURRENT},
            ]
        }
    )
    assert result["status"] == "failed"
    assert any(issue["rule"] == "target_collision" for issue in result["issues"])


def test_duplicate_target_is_rejected_even_for_same_hash() -> None:
    result = preview_numbering({"source_scheme": LEGACY, "records": [row("SEC-D1"), row("SEC-D1")]})
    assert result["status"] == "failed"


@pytest.mark.parametrize(
    "fingerprint,expected", [("a" * 64, "passed"), ("b" * 64, "failed"), (None, "missing")]
)
def test_existing_target_fingerprint(fingerprint: str | None, expected: str) -> None:
    existing = row("SEC-D4")
    if fingerprint is None:
        existing.pop("content_sha256")
    else:
        existing["content_sha256"] = fingerprint
    result = preview_numbering(
        {"source_scheme": LEGACY, "records": [row("SEC-D1")], "existing": [existing]}
    )
    assert result["status"] == expected
    assert result["release_authorized"] is False


def test_historical_case_ids_and_wrappers_are_supported() -> None:
    record = {
        "case": {"dataset_id": "SEC-D3", "case_id": "SECD3-0012", "content_sha256": "a" * 64},
        "trace": {"batch_id": "input_snapshot"},
    }
    before = copy.deepcopy(record)
    result = preview_numbering({"source_scheme": LEGACY, "records": [record]})
    proposal = result["records"][0]
    assert result["status"] == "passed"
    assert proposal["identifiers"][0]["target"] == "SECD1-0012"
    assert proposal["formal_unit_id_present"] is False
    assert record == before


def test_declared_references_use_the_same_single_mapping() -> None:
    first = {
        **row("SEC-D1"),
        "derived_from": ["SEC-D3-0001"],
        "paired_unit_id": "SEC-D4-0001",
        "retire_unit_ids": ["SEC-D3-0001"],
    }
    result = preview_numbering(
        {"source_scheme": LEGACY, "records": [first, row("SEC-D3"), row("SEC-D4")]}
    )
    assert result["status"] == "passed"
    assert [item["target"] for item in result["records"][0]["references"]] == [
        "SEC-D1-0001",
        "SEC-D1-0001",
        "SEC-D3-0001",
    ]


def test_missing_reference_is_reported() -> None:
    result = preview_numbering(
        {"source_scheme": LEGACY, "records": [{**row("SEC-D1"), "derived_from": ["SEC-D3-0010"]}]}
    )
    assert result["status"] == "missing"
    assert any(issue["rule"] == "reference_target" for issue in result["issues"])


def test_s5_scalar_derived_from_is_supported() -> None:
    record = {**row("QA-D4C"), "derived_from": "QA-D1-0001"}
    result = preview_numbering(
        {"source_scheme": CURRENT, "records": [record], "existing": [row("QA-D1")]}
    )
    assert result["status"] == "passed"
    assert result["records"][0]["references"][0]["target"] == "QA-D1-0001"


def test_review_text_metric_and_source_hash_are_preserved() -> None:
    record = {
        **row("SEC-D3"),
        "metric_id": "SEC-D3",
        "question": "SEC-D3 原文",
        "review": {"reference": "old:abc"},
    }
    before = copy.deepcopy(record)
    result = preview_numbering({"source_scheme": LEGACY, "records": [record]})
    assert record == before
    assert result["records"][0]["source_content_sha256"] == "a" * 64
    assert result["requires_revalidation"]


@pytest.mark.parametrize(
    "change",
    [
        {"unit_id": "SEC-D1-0001"},
        {"dataset_id": "SEC-D4"},
        {"content_sha256": None},
        {"content_sha256": 42},
        {"derived_from": "SEC-D1-0001"},
        {"numbering_scheme": "auto"},
    ],
)
def test_invalid_or_inconsistent_input(change: dict[str, object]) -> None:
    record = {**row("SEC-D3"), **change}
    result = preview_numbering({"source_scheme": LEGACY, "records": [record]})
    assert result["status"] in ("failed", "missing")


def test_original_record_fingerprint_is_reproducible() -> None:
    import json

    record = row("SEC-D1")
    result = preview_numbering({"source_scheme": LEGACY, "records": [record]})
    expected = hashlib.sha256(
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert result["records"][0]["source_record_sha256"] == expected


@pytest.mark.parametrize(
    "outer", [{"dataset": "SEC-D4"}, {"numbering_scheme": CURRENT}, {"content_sha256": "b" * 64}]
)
def test_nested_declarations_cannot_hide_conflicting_outer_values(outer: dict[str, object]) -> None:
    record = {**outer, "case": {**row("SEC-D3"), "numbering_scheme": LEGACY}}
    result = preview_numbering({"source_scheme": LEGACY, "records": [record]})
    assert result["status"] == "failed"


def test_existing_catalog_uses_current_scheme_and_unique_ids() -> None:
    duplicate = preview_numbering(
        {
            "source_scheme": LEGACY,
            "records": [row("SEC-D1")],
            "existing": [row("SEC-D4"), row("SEC-D4")],
        }
    )
    assert duplicate["status"] == "failed"
    wrong_scheme = preview_numbering(
        {
            "source_scheme": LEGACY,
            "records": [row("SEC-D1")],
            "existing": [{**row("SEC-D4"), "numbering_scheme": LEGACY}],
        }
    )
    assert wrong_scheme["status"] == "failed"


def test_existing_quota_file_layout_is_supported() -> None:
    result = preview_numbering(
        {
            "source_scheme": LEGACY,
            "records": [row("SEC-D1")],
            "quotas": {"datasets": {"SEC-D1": {"units": 100, "track": "PRIVATE"}}},
        }
    )
    assert result["proposed_quotas"] == {"SEC-D4": 100}


@pytest.mark.parametrize(
    "quotas", [{"SEC-D1": -1}, {"SEC-D1": True}, {"SEC-D9": 1}, {"SEC-D1": "100"}]
)
def test_invalid_quotas_are_rejected(quotas: dict[str, object]) -> None:
    from openkb_eval.datasets import ledger as lg

    with pytest.raises((ValueError, lg.InvalidEntry)):
        preview_numbering({"source_scheme": LEGACY, "records": [row("SEC-D1")], "quotas": quotas})
