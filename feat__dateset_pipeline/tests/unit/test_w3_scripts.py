"""Normal-entry-point tests for weekly demo and native material inspection."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest


def load_script(name: str) -> Any:
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def material_fixture(root: Path) -> tuple[Path, Path, Path]:
    handover = root / "handover"
    handover.mkdir()
    case = {
        "case_id": "QAD1-0001",
        "dataset_id": "QA-D1",
        "question": "Isolated fixture question",
        "gold_doc_ids": ["doc-1"],
        "difficulty": "easy",
        "relevance_grades": [{"doc_id": "doc-1", "grade": 3}],
    }
    (handover / "candidates.jsonl").write_text(
        json.dumps({"case": case, "trace": {"batch_id": "B-2026-11-02"}}) + "\n", encoding="utf-8"
    )
    (handover / "verification_facts.json").write_text(
        json.dumps({"QAD1-0001": ["Fixture answer"]}), encoding="utf-8"
    )
    (handover / "corpus.jsonl").write_text(
        json.dumps({"doc_id": "doc-1", "text": "Fixture answer"}) + "\n", encoding="utf-8"
    )
    report = root / "s3_report.json"
    report.write_text(
        json.dumps(
            {
                "batch_id": "B-2026-11-02",
                "diagnostic_only": True,
                "accepted": False,
                "pass_rate": None,
                "input_sha256": {
                    path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in handover.iterdir()
                },
            }
        ),
        encoding="utf-8",
    )
    s1 = root / "s1_report.json"
    s1.write_text(json.dumps({"batch_id": "B-2026-11-02"}), encoding="utf-8")
    return handover, report, s1


def test_material_sources_are_linked_and_original_ids_retained(tmp_path: Path) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    original = {path.name: path.read_bytes() for path in handover.iterdir()}
    result = tool.inspect_materials(handover, report, s1, tmp_path / "out")
    assert all(row["status"] == "passed" for row in result["inputs"])
    assert result["candidate_and_facts_ids_match"] is True
    assert result["status"] == "unimplemented"
    assert result["schema_preview"]["findings"] == []
    assert result["s3"]["accepted"] is False
    assert result["release_authorized"] is False
    projected = json.loads((tmp_path / "out/schema_preview.jsonl").read_text(encoding="utf-8"))
    assert projected["case"]["case_id"] == "QAD1-0001"
    assert "unit_id" not in projected["case"]
    assert all(path.read_bytes() == original[path.name] for path in handover.iterdir())


def test_material_wrong_hash_and_batch_are_detected(tmp_path: Path) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    data = json.loads(report.read_text(encoding="utf-8"))
    data["input_sha256"]["candidates.jsonl"] = "0" * 64
    data["batch_id"] = "B-2026-10-01"
    report.write_text(json.dumps(data), encoding="utf-8")
    result = tool.inspect_materials(handover, report, s1, tmp_path / "out")
    assert result["status"] == "failed"
    assert result["batch_ids_match"] is False
    assert (
        next(row for row in result["inputs"] if row["file"] == "candidates.jsonl")["status"]
        == "failed"
    )


def test_material_different_facts_ids_are_detected(tmp_path: Path) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    facts = handover / "verification_facts.json"
    facts.write_text(json.dumps({"QAD1-0002": ["another answer"]}), encoding="utf-8")
    data = json.loads(report.read_text(encoding="utf-8"))
    data["input_sha256"][facts.name] = hashlib.sha256(facts.read_bytes()).hexdigest()
    report.write_text(json.dumps(data), encoding="utf-8")
    result = tool.inspect_materials(handover, report, s1, tmp_path / "out")
    assert result["candidate_and_facts_ids_match"] is False
    assert result["status"] == "failed"


def test_material_null_question_is_a_specific_failure(tmp_path: Path) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    candidates = handover / "candidates.jsonl"
    data = json.loads(candidates.read_text(encoding="utf-8"))
    data["case"]["question"] = None
    candidates.write_text(json.dumps(data) + "\n", encoding="utf-8")
    result = tool.inspect_materials(handover, report, s1, tmp_path / "out")
    assert any(
        row["status"] == "failed" and "必填" in row["rule"]
        for row in result["schema_preview"]["findings"]
    )


def test_material_cli_partial_and_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    arguments = [
        "--handover",
        str(handover),
        "--s3-report",
        str(report),
        "--s1-report",
        str(s1),
        "--out",
        str(tmp_path / "out"),
    ]
    assert tool.main(arguments) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "unimplemented"
    before = (tmp_path / "out/material_check.json").read_bytes()
    assert tool.main(arguments) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "input_error"
    assert (tmp_path / "out/material_check.json").read_bytes() == before


def test_material_unsafe_relative_source_is_rejected(tmp_path: Path) -> None:
    tool = load_script("w3_material_check")
    handover, report, s1 = material_fixture(tmp_path)
    data = json.loads(report.read_text(encoding="utf-8"))
    data["input_sha256"]["../outside.json"] = "0" * 64
    report.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="路径不合规"):
        tool.inspect_materials(handover, report, s1, tmp_path / "out")


def test_weekly_demo_packages_checks_and_negative_controls(tmp_path: Path) -> None:
    tool = load_script("w3_verify")
    result = tool.run_demo(tmp_path / "demo")
    assert result["passed"] is True, result
    assert result["formal_units_added"] == 0
    assert result["release_authorized"] is False
    assert len(list((tmp_path / "demo/pending_review_package").iterdir())) == 6
    report = json.loads(
        (tmp_path / "demo/pending_review_package/validation_report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["reviewed"] is False
    groups = json.loads((tmp_path / "demo/seven_layers.json").read_text(encoding="utf-8"))["groups"]
    assert len(groups) == 7 and all(
        row["status"] == "passed" and not row["missing_checks"] for row in groups
    )
    recovered = json.loads(
        (tmp_path / "demo/logs/s5_sampling_recovered.json").read_text(encoding="utf-8")
    )
    layers = {row["layer"]: row["status"] for row in recovered["checks"]}
    assert layers["s3"] == layers["sampling"] == "passed"
