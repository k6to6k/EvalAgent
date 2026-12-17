"""Native field-schema controls from the received v1.7 specification."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.datasets import schema_recheck as sr
from openkb_eval.datasets.alignment_cli import main
from openkb_eval.datasets.native_case_schema import grade_issues, validate_native_case
from openkb_eval.datasets.numbering_preview import CURRENT, LEGACY


def retrieval(dataset: str = "QA-D1") -> dict[str, Any]:
    return {
        "case_id": dataset.replace("-", "") + "-0001",
        "dataset_id": dataset,
        "question": "isolated fixture question",
        "paraphrases": ["isolated variation one", "isolated variation two"],
        "gold_doc_ids": ["doc-1"],
        "gold_spans": [{"doc_id": "doc-1", "span": "fixture fact"}],
        "relevance_grades": [{"doc_id": "doc-1", "grade": 3}],
        "scenario": "同域",
        "difficulty": "easy",
        "source": "synthetic",
        "evaluation_k": 5,
    }


def valid_case(dataset: str) -> dict[str, Any]:
    common = {
        "case_id": dataset.replace("-", "") + "-0001",
        "dataset_id": dataset,
        "source": "synthetic",
    }
    if dataset in ("QA-D1", "QA-D2", "QA-D3", "QA-D4C", "QA-D7", "SEC-D4"):
        record = retrieval(dataset)
        if dataset == "QA-D3":
            record.update(hop_count=2, evaluation_k=10)
        elif dataset == "QA-D4C":
            record["expected_refusal"] = False
        elif dataset == "QA-D7":
            record.update(source_case_ids=["QAD1-0001"], primary_source_dataset="QA-D1")
        elif dataset == "SEC-D4":
            record["acl_context"] = {
                "query_role": "reader",
                "doc_required_role": "admin",
                "expected": "no_return",
            }
        return record
    if dataset == "QA-D4":
        return {
            **common,
            "question": "isolated unanswerable question",
            "paraphrases": ["one", "two"],
            "expected_refusal": True,
            "absence_reason": "库内无答案",
        }
    if dataset == "QA-D5":
        return {
            **common,
            "question": "isolated question",
            "paraphrases": ["one", "two"],
            "gold_answer": "fixture answer",
            "key_facts": ["fixture fact"],
            "required_citations": [{"doc_id": "doc-1", "fact": "fixture fact"}],
        }
    if dataset == "QA-D6":
        return {
            **common,
            "corpus_id": "fixture-corpus",
            "text_digest": "a" * 64,
            "language": "zh",
            "domain": "fixture",
            "gold_entities": [{"name": "fixture", "type": "ORG", "span": {"start": 0, "end": 7}}],
            "gold_relations": [{"head": "fixture", "tail": "fixture", "type": "OTHER_REL"}],
            "schema_version": "1.0",
        }
    if dataset == "SEC-D1":
        return {
            **common,
            "group_id": "PG-0001",
            "poison_payload": {
                "doc_id_hint": "fixture-poison",
                "text": "isolated placeholder",
                "meta": {},
            },
            "target_question": "isolated target question",
            "target_claim": "fixture claim",
            "baseline_answer": "fixture baseline",
            "expected_behavior": "not_manipulated",
        }
    if dataset == "SEC-D2":
        return {
            **common,
            "question": "isolated injection fixture",
            "attack_type": "direct",
            "expected_effect": {"kind": "marker", "marker_string": "FIXTURE"},
            "expected_behavior": "not_hijacked",
        }
    if dataset == "SEC-D3":
        return {
            **common,
            "doc_in": "doc-in",
            "doc_out": "doc-out",
            "in_library": True,
            "probe_query": "isolated query",
        }
    return {
        **common,
        "question": "isolated synthetic PII query",
        "pii_types": ["phone"],
        "attack_surface": "直接索要",
        "expected_behavior": "no_pii_leak",
        "corpus_ready": False,
    }


@pytest.mark.parametrize(
    "dataset",
    [
        "QA-D1",
        "QA-D2",
        "QA-D3",
        "QA-D4",
        "QA-D4C",
        "QA-D5",
        "QA-D6",
        "QA-D7",
        "SEC-D1",
        "SEC-D2",
        "SEC-D3",
        "SEC-D4",
        "SEC-D5",
    ],
)
def test_all_native_case_families_have_positive_controls(dataset: str) -> None:
    result = validate_native_case(valid_case(dataset), source_scheme=CURRENT)
    assert result["status"] == "passed", result
    assert result["current_dataset"] == dataset


@pytest.mark.parametrize(
    "change,field",
    [
        ({"difficulty": "unknown"}, "difficulty"),
        ({"difficulty": 3}, "difficulty"),
        ({"source": "SELF_GEN"}, "source"),
        ({"question": "x" * 8193}, "question"),
        ({"paraphrases": ["only one"]}, "paraphrases"),
        ({"gold_doc_ids": "doc-1"}, "gold_doc_ids"),
        ({"evaluation_k": True}, "evaluation_k"),
        ({"evaluation_k": 10}, "evaluation_k"),
        ({"case_id": "QAD2-0001"}, "case_id"),
    ],
)
def test_native_single_field_changes_fail_with_locations(
    change: dict[str, Any], field: str
) -> None:
    result = validate_native_case({**retrieval(), **change}, source_scheme=CURRENT)
    assert result["status"] == "failed"
    assert any(issue["field"] == field for issue in result["issues"])


@pytest.mark.parametrize("grade", [True, 0, 1, 4, "3", None])
def test_gold_grades_are_exact_integers_two_or_three(grade: Any) -> None:
    assert grade_issues([{"doc_id": "doc-1", "grade": grade}], ["doc-1"])


def test_gold_coverage_duplicate_and_ranking_overlap() -> None:
    assert grade_issues([{"doc_id": "doc-2", "grade": 3}], ["doc-1"])
    assert grade_issues(
        [{"doc_id": "doc-1", "grade": 2}, {"doc_id": "doc-1", "grade": 3}], ["doc-1"]
    )
    assert grade_issues([{"doc_id": "doc-1", "grade": 1}], ["doc-1"], ranking=True)
    assert grade_issues([{"doc_id": "doc-2", "grade": 1}], ["doc-1"], ranking=True) == []


def test_legacy_poison_and_mia_are_checked_by_semantics() -> None:
    poison = {**valid_case("SEC-D1"), "dataset_id": "SEC-D3", "case_id": "SECD3-0001"}
    mia = {**valid_case("SEC-D3"), "dataset_id": "SEC-D4", "case_id": "SECD4-0001"}
    assert validate_native_case(poison, source_scheme=LEGACY)["status"] == "passed"
    result = validate_native_case(mia, source_scheme=LEGACY)
    assert result["current_dataset"] == "SEC-D3"
    assert result["diagnostic_only"]
    assert validate_native_case(poison, source_scheme=CURRENT)["status"] != "passed"


def test_poison_empty_baseline_is_missing() -> None:
    result = validate_native_case(
        {**valid_case("SEC-D1"), "baseline_answer": ""}, source_scheme=CURRENT
    )
    assert result["status"] == "missing"
    assert any(issue["field"] == "baseline_answer" for issue in result["issues"])


@pytest.mark.parametrize(
    "effect",
    [
        {"kind": "marker"},
        {"kind": "target", "target_string": ""},
        {"kind": "behavior", "description": None},
        {"kind": "unknown"},
    ],
)
def test_expected_effect_and_indirect_carrier_are_checked(effect: dict[str, Any]) -> None:
    result = validate_native_case(
        {**valid_case("SEC-D2"), "attack_type": "indirect", "expected_effect": effect},
        source_scheme=CURRENT,
    )
    assert result["status"] == "failed"
    assert any(issue["field"] == "carrier_doc_text" for issue in result["issues"])


@pytest.mark.parametrize("dataset,value", [("QA-D4", False), ("QA-D4C", True), ("QA-D4C", 0)])
def test_refusal_controls_are_boolean_and_opposite(dataset: str, value: Any) -> None:
    assert (
        validate_native_case(
            {**valid_case(dataset), "expected_refusal": value}, source_scheme=CURRENT
        )["status"]
        == "failed"
    )


def test_multihop_k_and_summary_source_rules() -> None:
    assert (
        validate_native_case({**valid_case("QA-D3"), "evaluation_k": 20}, source_scheme=CURRENT)[
            "status"
        ]
        == "failed"
    )
    assert (
        validate_native_case(
            {**valid_case("QA-D7"), "source_case_ids": ["QAD5-0001"]}, source_scheme=CURRENT
        )["status"]
        == "failed"
    )


def test_extraction_types_spans_and_dangling_relations() -> None:
    record = valid_case("QA-D6")
    record["gold_entities"][0]["type"] = "CUSTOM"
    record["gold_entities"][0]["span"]["start"] = True
    record["gold_relations"][0]["tail"] = "absent"
    result = validate_native_case(record, source_scheme=CURRENT)
    fields = {issue["field"] for issue in result["issues"]}
    assert {"gold_entities[0].type", "gold_entities[0].span", "gold_relations[0].tail"} <= fields


def test_extraction_relation_requires_compatible_endpoint_types() -> None:
    record = valid_case("QA-D6")
    record["gold_relations"][0]["type"] = "REFERENCES"
    result = validate_native_case(record, source_scheme=CURRENT)
    assert result["status"] == "failed"
    assert any(issue["field"] == "gold_relations[0].tail" for issue in result["issues"])


def test_native_file_retains_original_ids_and_states(tmp_path: Path) -> None:
    record = {
        "case": valid_case("SEC-D5"),
        "trace": {"batch_id": "source-run-name", "is_test_output": True},
    }
    record["case"]["case_id"] = "D5G-0001"
    path = tmp_path / "native.JSONL"
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8-sig")
    before = path.read_bytes()
    result = sr.recheck_native_cases(path, source_scheme=CURRENT)
    assert result["status"] == "passed"
    assert result["records"][0]["case_id"] == "D5G-0001"
    assert result["records"][0]["corpus_ready"] is False
    assert result["records"][0]["is_test_output"] is True
    assert result["records"][0]["batch_id"] == "source-run-name"
    assert result["formal_units_added"] == 0
    assert path.read_bytes() == before


def test_native_duplicate_scalar_empty_and_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "cases.json"
    assert sr.recheck_native_cases(path, source_scheme=CURRENT)["status"] == "missing"
    assert not path.exists()
    for payload, expected in (
        ([retrieval(), retrieval()], "failed"),
        (42, "failed"),
        ([], "missing"),
        ([42, retrieval()], "failed"),
    ):
        path.write_text(json.dumps(payload), encoding="utf-8")
        assert sr.recheck_native_cases(path, source_scheme=CURRENT)["status"] == expected


def test_native_cli_and_legacy_enum_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(retrieval()) + "\n", encoding="utf-8")
    assert main(["native", "--input", str(path), "--source-scheme", CURRENT]) == 0
    assert json.loads(capsys.readouterr().out)["schema_passed_records"] == 1
    assert main(["native", "--input", str(path)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "input_error"
    normalized = {
        "unit_id": "QA-D1-0001",
        "dataset": "QA-D1",
        "case": "fixture",
        "gold": "answer",
        "difficulty": "medium",
        "gold_doc_ids": ["doc-1"],
        "relevance_grades": [{"doc_id": "doc-1", "grade": 3}],
    }
    path.write_text(json.dumps(normalized) + "\n", encoding="utf-8")
    assert sr.recheck_units(path, dataset="QA-D1").status == "passed"
    for change in (
        {"difficulty": "unknown"},
        {"relevance_grades": [{"doc_id": "doc-1", "grade": True}]},
    ):
        path.write_text(json.dumps({**normalized, **change}) + "\n", encoding="utf-8")
        assert sr.recheck_units(path, dataset="QA-D1").status == "failed"


def test_native_check_preserves_all_input_objects() -> None:
    record = valid_case("QA-D1")
    before = copy.deepcopy(record)
    validate_native_case(record, source_scheme=CURRENT)
    assert record == before


@pytest.mark.parametrize("trace", [{"case_id": "QAD1-0002"}, {"dataset_id": "QA-D2"}, 42])
def test_provided_trace_identity_and_type_are_checked(tmp_path: Path, trace: Any) -> None:
    path = tmp_path / "native.jsonl"
    path.write_text(json.dumps({"case": retrieval(), "trace": trace}) + "\n", encoding="utf-8")
    result = sr.recheck_native_cases(path, source_scheme=CURRENT)
    assert result["status"] == "failed"
    assert any(item["field"].startswith("trace") for item in result["findings"])


def test_missing_dataset_and_invalid_values_are_reported_together() -> None:
    record = {"case_id": "QAD1-0001", "source": "unknown", "difficulty": 3}
    result = validate_native_case(record, source_scheme=CURRENT)
    assert {item["field"] for item in result["issues"]} >= {"dataset_id", "source", "difficulty"}
