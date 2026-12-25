"""P0-1: N2 target sync failures must block observation advancement and be repairable.

Uses the real coordinator/provider path from test_retest_auto_sync with a fake
runner contract; SQLite triggers simulate run/origin/report write failures.
No network, no real injection.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from openkb_eval.agent_sync import _ORIGIN_SCHEMA
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError

from tests.unit.evolve.test_retest_auto_sync import (
    BATCH, RUN, TASK, _management, _payload, _request,
)


def _trigger(conn: sqlite3.Connection, name: str, table: str, event: str = "INSERT") -> None:
    conn.execute(
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} "
        f"BEGIN SELECT RAISE(ABORT, 'simulated {table} {event.lower()} failure'); END"
    )
    conn.commit()


def _ensure_origin(conn: sqlite3.Connection) -> None:
    conn.execute(_ORIGIN_SCHEMA)
    conn.commit()


def _drop(conn: sqlite3.Connection, name: str) -> None:
    conn.execute(f"DROP TRIGGER {name}")
    conn.commit()


def _add_report(out_dir: Path) -> None:
    conn = sqlite3.connect(out_dir / "report_store.db")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS report_snapshots (id TEXT PRIMARY KEY, created TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    payload = {
        "id": "R5-test", "type": "R5", "source_batch_ids": [BATCH],
        "tested_system": "fastgpt", "adapter_id": "fg_whitebox",
        "status": "awaiting_agent", "title": "fake R5",
    }
    conn.execute("DELETE FROM report_snapshots")
    conn.execute("INSERT INTO report_snapshots VALUES (?,?,?)", ("R5-test", "2026-12-24T00:00:00+00:00", json.dumps(payload)))
    conn.commit(); conn.close()


def test_n2_run_insert_failure_blocks_and_retry_projects_once(tmp_path: Path) -> None:
    svc, coord, _out = _management(tmp_path, _payload(status="completed"))
    conn = svc.connection
    _ensure_origin(conn)
    try:
        _trigger(conn, "fail_n2_run", "run")
        with pytest.raises(ProposalLifecycleError) as caught:
            coord._lookup(_request())
        assert caught.value.error_code == "REPORT_SYNC_FAILED"
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 0
        assert len(coord.report_syncs) == 1
        assert coord.report_syncs[0]["target_synced"] is False
        assert coord.report_syncs[0]["summary"]["errors"] == 1

        _drop(conn, "fail_n2_run")
        batch = coord._lookup(_request())
        assert batch is not None and batch.batch_id == BATCH
        assert conn.execute("SELECT COUNT(*) FROM run WHERE run_code=?", (BATCH,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_meta").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
        origin = conn.execute("SELECT * FROM management_run_origin").fetchone()
        assert origin["batch_id"] == BATCH and origin["task_id"] == TASK
        assert origin["cycle_id"] == "observation-1" and origin["purpose"] == "gain_observation"
        assert len(coord.report_syncs) == 2
        assert coord.report_syncs[-1]["target_synced"] is True
        assert coord.report_syncs[-1]["summary"]["runs"] == 1
        # Replay still does not duplicate or change source.
        assert coord._lookup(_request()) is not None
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
    finally:
        svc.close()


def test_n2_origin_insert_failure_rolls_back_run_and_meta(tmp_path: Path) -> None:
    svc, coord, _out = _management(tmp_path, _payload(status="completed"))
    conn = svc.connection
    _ensure_origin(conn)
    try:
        _trigger(conn, "fail_n2_origin", "management_run_origin")
        with pytest.raises(ProposalLifecycleError) as caught:
            coord._lookup(_request())
        assert caught.value.error_code == "REPORT_SYNC_FAILED"
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM management_run_meta").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 0
        assert coord.report_syncs[-1]["target_synced"] is False
        assert coord.report_syncs[-1]["summary"]["errors"] == 1

        _drop(conn, "fail_n2_origin")
        batch = coord._lookup(_request())
        assert batch is not None and batch.batch_id == BATCH
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_meta").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
        assert coord.report_syncs[-1]["target_synced"] is True
    finally:
        svc.close()


def test_n2_report_failure_is_pending_not_target_failure_and_retry_completes(tmp_path: Path) -> None:
    svc, coord, out_dir = _management(tmp_path, _payload(status="completed"))
    _add_report(out_dir)
    conn = svc.connection
    try:
        _trigger(conn, "fail_n2_report", "report")
        batch = coord._lookup(_request())
        assert batch is not None and batch.batch_id == BATCH
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 0
        record = coord.report_syncs[-1]
        assert record["target_synced"] is True
        assert record["reports"]["errors"] == 1
        assert record["state"] == "partial"
        # Target run is bound; report is separately pending, not a fake gain.
        run = conn.execute("SELECT * FROM run WHERE run_code=?", (BATCH,)).fetchone()
        bound = svc._bind_observation_batch(
            {"id": 100, "run_id": 999, "adapter_id": int(run["adapter_id"]), "target_id": "fastgpt"},
            {"batch_id": BATCH, "task_id": TASK, "metrics": [{
                "metric_id": "recall_in_domain",
                "result_ref": f"report-store://{BATCH}/recall_in_domain?run={RUN}&task={TASK}",
            }]},
            cycle_id="observation-1",
        )
        assert bound["run_id"] == int(run["id"])

        _drop(conn, "fail_n2_report")
        assert coord._lookup(_request()) is not None
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
        last = coord.report_syncs[-1]
        assert last["target_synced"] is True and last["reports"]["errors"] == 0
        assert last["state"] == "complete"
    finally:
        svc.close()


def test_n2_missing_target_batch_is_not_advanced(tmp_path: Path) -> None:
    svc, coord, out_dir = _management(tmp_path, _payload(status="completed"))
    conn = svc.connection
    try:
        # Delete the target batch from the per-request store: no other batch
        # exists, so sync must fail closed rather than report success.
        c = sqlite3.connect(out_dir / "report_store.db")
        c.execute("DELETE FROM eval_batches")
        c.execute("DELETE FROM eval_batch_runs")
        c.commit(); c.close()
        with pytest.raises(ProposalLifecycleError) as caught:
            coord._lookup(_request())
        assert caught.value.error_code == "REPORT_SYNC_FAILED"
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        assert coord.report_syncs[-1]["target_synced"] is False
    finally:
        svc.close()
