"""Regression coverage for read-only ID checks and shared ledger rules."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.unit_id_check import check_batch
from openkb_eval.datasets.unit_id_check_cli import main


def batch(
    batch_id: str = "test-initial", *, dataset: str = "QA-D1", number: int = 1
) -> lg.BatchRecord:
    return lg.BatchRecord(
        batch_id,
        "released",
        units=(lg.make_unit(dataset, number, content="first"),),
        dataset=dataset,
        version="1.0.0",
        review=lg.mock_review("id-check-fixture"),
    )


def seed(path: Path, *, dataset: str = "QA-D1") -> lg.BatchRecord:
    record = batch(dataset=dataset)
    with lg.Ledger(path) as ledger:
        ledger.submit(record, quotas={dataset: 20}, mode="mock")
    return record


def payload(record: lg.BatchRecord) -> dict:
    return json.loads(json.dumps(dataclasses.asdict(record)))


def test_missing_ledger_is_partial() -> None:
    result = check_batch(payload(batch()))
    assert result.status == "missing"
    assert result.as_dict()["release_authorized"] is False


def test_batch_duplicates_are_reported() -> None:
    value = payload(batch())
    value["units"] *= 2
    result = check_batch(value)
    assert result.status == "failed"
    assert result.checks[0]["unit_ids"] == ["QA-D1-0001"]


@pytest.mark.parametrize("invalid", [None, 42, "A" * 64, "bad"])
def test_invalid_content_hash(invalid: object) -> None:
    value = payload(batch())
    value["units"][0]["content_sha256"] = invalid
    assert check_batch(value).status == "failed"


def test_replay_and_bad_replay_count(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    record = seed(path)
    assert check_batch(payload(record), ledger_path=path).classification == "replay"
    value = payload(record)
    value["unit_count"] = 99
    assert check_batch(value, ledger_path=path).status == "failed"


def test_same_batch_other_content_is_conflict(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    record = seed(path)
    changed = dataclasses.replace(record, units=(lg.make_unit("QA-D1", 1, content="changed"),))
    result = check_batch(payload(changed), ledger_path=path)
    assert result.status == "failed"
    assert any(
        item["rule"] == "batch_identity" and item["status"] == "failed" for item in result.checks
    )


@pytest.mark.parametrize("content", ["first", "changed"])
def test_cross_batch_id_conflict(tmp_path: Path, content: str) -> None:
    path = tmp_path / "ledger.sqlite"
    initial = seed(path)
    record = dataclasses.replace(
        initial,
        batch_id="next",
        version="1.1.0",
        previous_version="1.0.0",
        change_kind="expand",
        units=(lg.make_unit("QA-D1", 1, content=content),),
    )
    result = check_batch(payload(record), ledger_path=path)
    assert result.status == "failed"
    assert any(
        item["rule"] == "cross_batch_ids" and item["status"] == "failed" for item in result.checks
    )


def test_new_ids_and_frozen_version(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    record = seed(path)
    expanded = dataclasses.replace(
        record,
        batch_id="next",
        version="1.1.0",
        previous_version="1.0.0",
        change_kind="expand",
        units=(lg.make_unit("QA-D1", 2, content="next"),),
    )
    assert check_batch(payload(expanded), ledger_path=path).classification == "available"
    frozen = dataclasses.replace(expanded, version="1.0.0", previous_version=None)
    assert check_batch(payload(frozen), ledger_path=path).status == "failed"


@pytest.mark.parametrize("version, expected", [("2.0.0", "passed"), ("1.1.0", "failed")])
def test_legal_gold_revision(tmp_path: Path, version: str, expected: str) -> None:
    path = tmp_path / "ledger.sqlite"
    initial = seed(path)
    revision = dataclasses.replace(
        initial,
        batch_id="revision",
        version=version,
        previous_version="1.0.0",
        change_kind="gold_revision",
        retire_unit_ids=("QA-D1-0001",),
        units=(lg.make_unit("QA-D1", 1, content="new gold"),),
    )
    result = check_batch(payload(revision), ledger_path=path)
    assert result.status == expected
    if expected == "passed":
        assert result.classification == "legal_revision"


def test_public_replacement_stays_rejected(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    initial = seed(path, dataset="QA-D2")
    replacement = dataclasses.replace(
        initial,
        batch_id="replace",
        version="1.0.1",
        previous_version="1.0.0",
        change_kind="equivalent_replacement",
        retire_unit_ids=("QA-D2-0001",),
        units=(lg.make_unit("QA-D2", 2, content="next"),),
    )
    assert check_batch(payload(replacement), ledger_path=path).status == "failed"


def test_database_and_effective_state_are_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    record = seed(path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = check_batch(payload(record), ledger_path=path)
    assert report.classification == "replay"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1


def test_live_wal_commits_are_visible(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    initial = batch()
    expanded = dataclasses.replace(
        initial,
        batch_id="expanded",
        version="1.1.0",
        previous_version="1.0.0",
        change_kind="expand",
        units=(lg.make_unit("QA-D1", 2, content="second"),),
    )
    with lg.Ledger(path) as writer:
        writer.submit(initial, quotas={"QA-D1": 20}, mode="mock")
        writer.submit(expanded, quotas={"QA-D1": 20}, mode="mock")
        assert Path(str(path) + "-wal").is_file()
        incoming = dataclasses.replace(
            expanded, batch_id="incoming", version="1.2.0", previous_version="1.1.0"
        )
        result = check_batch(payload(incoming), ledger_path=path)
        assert result.status == "failed"
        assert any(
            item["rule"] == "cross_batch_ids" and item["status"] == "failed"
            for item in result.checks
        )
        assert writer.effective_total() == 2


def test_draft_invalid_version_is_a_structured_failure(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    initial = seed(path)
    draft = dataclasses.replace(initial, batch_id="draft", state="draft", version="bad")
    result = check_batch(payload(draft), ledger_path=path)
    assert result.status == "failed"
    assert any(
        item["rule"] == "batch_structure" and item["status"] == "failed" for item in result.checks
    )


def test_cli_missing_database_does_not_create_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "input.json"
    path.write_text(json.dumps(payload(batch())), encoding="utf-8")
    missing = tmp_path / "absent" / "ledger.sqlite"
    assert main(["--batch", str(path), "--ledger", str(missing)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "input_error"
    assert not missing.exists()


def test_cli_valid_replay_and_partial(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "ledger.sqlite"
    record = seed(path)
    input_file = tmp_path / "input.json"
    input_file.write_text(json.dumps(payload(record)), encoding="utf-8")
    assert main(["--batch", str(input_file), "--ledger", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["classification"] == "replay"
    assert main(["--batch", str(input_file)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "missing"


def test_cli_bad_json_and_schema_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_file = tmp_path / "bad.json"
    input_file.write_text("[]", encoding="utf-8")
    assert main(["--batch", str(input_file)]) == 3
    capsys.readouterr()
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE meta(key TEXT, value TEXT)")
        connection.execute("INSERT INTO meta VALUES('schema_version','old')")
    input_file.write_text(json.dumps(payload(batch())), encoding="utf-8")
    assert main(["--batch", str(input_file), "--ledger", str(path)]) == 3
    assert "schema_version" in json.loads(capsys.readouterr().out)["error"]
