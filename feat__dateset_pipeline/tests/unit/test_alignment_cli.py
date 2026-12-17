"""Exercise the public CLI, including stdout JSON and read-only input handling."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.datasets.alignment_cli import main


@pytest.mark.parametrize(
    "payload,expected",
    [
        (
            {
                "source_scheme": "legacy_gold",
                "records": [
                    {"dataset": "SEC-D1", "unit_id": "SEC-D1-0001", "content_sha256": "a" * 64}
                ],
            },
            0,
        ),
        ({"records": [{"dataset": "SEC-D1", "unit_id": "SEC-D1-0001"}]}, 1),
        (
            {
                "source_scheme": "legacy_gold",
                "records": [{"dataset": "SEC-D1", "unit_id": "SEC-D1-0001"}],
            },
            2,
        ),
        ({"records": []}, 3),
        (42, 3),
    ],
)
def test_numbering_cli_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: Any, expected: int
) -> None:
    path = tmp_path / "input.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()
    assert main(["numbering", "--input", str(path)]) == expected
    assert json.loads(capsys.readouterr().out)["status"]
    assert path.read_bytes() == before


def test_missing_input_and_bad_encoding_are_structured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing.json"
    assert main(["numbering", "--input", str(path)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "input_error"
    assert not path.exists()
    path.write_bytes(b"\xff\xff")
    assert main(["numbering", "--input", str(path)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "input_error"


def test_group_and_compare_commands_reject_missing_structure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "input.json"
    path.write_text("{}", encoding="utf-8")
    for command in ("group", "compare"):
        assert main([command, "--input", str(path)]) == 3
        assert json.loads(capsys.readouterr().out)["status"] == "input_error"


def test_group_cli_reports_applied_and_duplicate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from openkb_eval.datasets import ledger as lg

    record = {
        "batch_id": "CLI-DEMO",
        "dataset": "QA-D1",
        "version": "1.0.0",
        "state": "released",
        "units": [{"unit_id": "QA-D1-0001", "dataset": "QA-D1", "content_sha256": "a" * 64}],
        "review": lg.mock_review("CLI-DEMO"),
    }
    proposal = {
        "release_id": "CLI-GROUP",
        "release_version": "2.0.0",
        "numbering_scheme": "prototype_20261113",
        "batches": [record],
    }
    path = tmp_path / "group.json"
    path.write_text(
        json.dumps({"quotas": {"QA-D1": 3}, "proposals": [proposal, proposal]}), encoding="utf-8"
    )
    assert main(["group", "--input", str(path)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["outcomes"][0]["receipt"]["status"] == "applied"
    assert report["outcomes"][1]["receipt"]["status"] == "duplicate"
    assert report["release_authorized"] is False
