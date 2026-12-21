"""T8: connection owners close on success, handled exceptions and repeated open/close."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

import pytest

from openkb_eval.agent_core.models import AgentRunLog, AgentRunTerminalState, TriggerInfo, TriggerLevel
from openkb_eval.agent_core.persistence import SqliteRunLogStore
from openkb_eval.evolve import report_store_retest


AGENT = Path(__file__).resolve().parents[3]


def _assert_closed(connection: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def _report_store(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE eval_batches(batch_id TEXT, payload TEXT);"
            "CREATE TABLE eval_batch_runs(batch_id TEXT, run_id TEXT);"
        )
        payload = {"status": "completed", "finished_at": "2026-12-21T00:00:00Z"}
        db.execute("INSERT INTO eval_batches VALUES (?,?)", ("B-1", json.dumps(payload)))
        db.execute("INSERT INTO eval_batch_runs VALUES (?,?)", ("B-1", "RUN-20261221-0001"))


def test_report_store_read_closes_on_success_and_sqlite_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = tmp_path / "report_store.db"
    _report_store(good)
    opened: list[sqlite3.Connection] = []
    real = report_store_retest._read_only

    def tracked(path: Path) -> sqlite3.Connection:
        connection = real(path)
        opened.append(connection)
        return connection

    monkeypatch.setattr(report_store_retest, "_read_only", tracked)
    loaded = report_store_retest._load_batch(good)
    assert loaded is not None and loaded[:2] == ("RUN-20261221-0001", "B-1")
    assert len(opened) == 1
    _assert_closed(opened[0])

    corrupt = tmp_path / "not-report.sqlite"
    corrupt.write_bytes(b"not a sqlite database")
    assert report_store_retest._load_batch(corrupt) is None
    assert len(opened) == 2
    _assert_closed(opened[1])


def _load_preview():
    path = AGENT / "app.py"
    spec = importlib.util.spec_from_file_location("preview_resource_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_preview_shared_db_closes_on_success_and_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_preview()
    db = tmp_path / "shared.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(
            "CREATE TABLE run(id INTEGER PRIMARY KEY, run_code TEXT, started_at TEXT);"
            "CREATE TABLE run_metric(run_id INTEGER, metric_code TEXT, caliber_json TEXT);"
        )
        conn.execute("INSERT INTO run VALUES (1,'FORMAL-A','2026-12-17T00:00:00Z')")
        conn.execute(
            "INSERT INTO run_metric VALUES (1,'recall_multi_hop',?)",
            (json.dumps({"scopes": [{"record_kind": "formal"}]}),),
        )
    opened: list[sqlite3.Connection] = []
    real = sqlite3.connect

    def tracked(*args, **kwargs):
        connection = real(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked)
    monkeypatch.setattr(module, "_SHARED_DB", db)
    assert module._latest_shared_run_code() == "FORMAL-A"
    assert len(opened) == 1
    _assert_closed(opened[0])

    monkeypatch.setattr(module, "_SHARED_DB", tmp_path / "absent.sqlite")
    with pytest.raises(RuntimeError, match="共享库文件不存在"):
        module._latest_shared_run_code()
    assert len(opened) == 1  # no connection opened on pre-open validation error

    empty = tmp_path / "empty.sqlite"
    with closing(real(empty)) as conn, conn:
        conn.executescript(
            "CREATE TABLE run(id INTEGER PRIMARY KEY, run_code TEXT, started_at TEXT);"
        )
    monkeypatch.setattr(module, "_SHARED_DB", empty)
    with pytest.raises(RuntimeError, match="无记录"):
        module._latest_shared_run_code()
    assert len(opened) == 2
    _assert_closed(opened[1])


def test_owned_run_log_store_survives_repeated_start_and_releases_handle(tmp_path: Path) -> None:
    path = tmp_path / "runs.sqlite"
    log = AgentRunLog(
        run_id="RUN-RESOURCE-1",
        trigger=TriggerInfo(level=TriggerLevel.T2, source="resource-test",
                            timestamp=datetime.now(timezone.utc)),
        stages=[], terminal_state=AgentRunTerminalState.COMPLETED,
        completed_scope="PERCEIVING", rules_version="test",
    )
    first = SqliteRunLogStore(path)
    first.save(log)
    first.close()
    _assert_closed(first._conn)
    for _ in range(2):
        with SqliteRunLogStore(path) as reopened:
            assert reopened.get("RUN-RESOURCE-1") == log
        _assert_closed(reopened._conn)
