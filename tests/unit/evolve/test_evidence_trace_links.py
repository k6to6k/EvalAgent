"""T4: same-order observation binding must use authoritative batch→RUN links.

These tests reproduce the real cross-store collision: every retest report
store uses its own local ``RUN-20261222-0001`` while the management DB also
contains a failed historical RUN with the same display code.  The binding must
prefer the synced batch relation and must never guess from the local string.
"""
from __future__ import annotations

import sqlite3

import pytest

from openkb_eval.evolve.management.common import ApiError
from openkb_eval.evolve.management.evidence_trace import (
    is_report_store_local_run, parse_archive_filters,
)
from openkb_eval.evolve.management.service import ManagementService


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE run(id INTEGER PRIMARY KEY, run_code TEXT, adapter_id INTEGER, status TEXT);"
        "CREATE TABLE management_run_meta(run_id INTEGER, request_id TEXT, deleted_at TEXT);"
    )
    conn.execute("INSERT INTO run VALUES (1, 'RUN-20261222-0001', 7, 'failed')")
    conn.execute("INSERT INTO run VALUES (2, 'batch-obs-1', 7, 'completed')")
    conn.execute("INSERT INTO run VALUES (3, 'batch-obs-2', 7, 'completed')")
    conn.execute("INSERT INTO run VALUES (4, 'batch-recovery', 7, 'completed')")
    conn.execute("INSERT INTO run VALUES (5, 'RUN-ORIGINAL-EVENT', 7, 'completed')")
    for run_id, batch in ((2, "batch-obs-1"), (3, "batch-obs-2"), (4, "batch-recovery")):
        conn.execute(
            "INSERT INTO management_run_meta VALUES (?,?,NULL)",
            (run_id, f"sync-report-store:{batch}"),
        )
    conn.commit()
    return conn


def _service() -> ManagementService:
    svc = object.__new__(ManagementService)
    svc._connection = _db()
    return svc


def _batch(batch_id: str, task_id: str, local_run: str = "RUN-20261222-0001") -> dict:
    return {
        "batch_id": batch_id, "task_id": task_id,
        "metrics": [{
            "metric_id": "recall_multi_hop",
            "result_ref": f"report-store://{batch_id}/recall_multi_hop?run={local_run}&task={task_id}",
        }],
    }


def _event(original_run_id: int = 5) -> dict:
    return {"id": 10, "run_id": original_run_id, "adapter_id": 7, "target_id": "wiki_zh"}


def test_local_run_string_is_recognized_as_non_authoritative() -> None:
    assert is_report_store_local_run("RUN-20261222-0001") is True
    assert is_report_store_local_run("batch-obs-1") is False
    assert is_report_store_local_run("") is False


def test_synced_batch_prefers_management_run_over_colliding_local_run() -> None:
    svc = _service()
    out = svc._bind_observation_batch(
        _event(), _batch("batch-obs-1", "RETEST-aaaaaaaaaaaaaaaaaaaa"), cycle_id="observation-1",
    )
    assert out["run_id"] == 2 and out["run_code"] == "batch-obs-1"
    assert out["source"] == "management_run_meta.request_id"
    assert out["collision_ignored"] is True
    assert out["locator_run"] == "RUN-20261222-0001"


def test_two_cycles_and_recovery_share_local_run_but_bind_distinct_management_runs() -> None:
    svc = _service()
    obs1 = svc._bind_observation_batch(
        _event(), _batch("batch-obs-1", "RETEST-aaaaaaaaaaaaaaaaaaaa"), cycle_id="observation-1",
    )
    obs2 = svc._bind_observation_batch(
        _event(), _batch("batch-obs-2", "RETEST-bbbbbbbbbbbbbbbbbbbb"), cycle_id="observation-2",
    )
    recovery = svc._bind_observation_batch(
        _event(), _batch("batch-recovery", "RETEST-cccccccccccccccccccc"),
        cycle_id="rollback:proposal-event:x",
    )
    assert (obs1["run_id"], obs2["run_id"], recovery["run_id"]) == (2, 3, 4)
    assert obs2["run_id"] != recovery["run_id"]
    assert obs1["run_id"] != obs2["run_id"]


def test_local_run_without_synced_batch_cannot_bind_management_run() -> None:
    svc = _service()
    batch = _batch("batch-unknown", "RETEST-dddddddddddddddddddd")
    with pytest.raises(ApiError) as exc:
        svc._bind_observation_batch(_event(), batch, cycle_id="observation-2")
    assert exc.value.code == 2041
    # It must fail closed; depending on whether the colliding historical RUN is
    # failed or completed the concrete message is the failed status or the
    # local-RUN-not-authoritative explanation.
    assert "尚未完成" in exc.value.message or "不能单独绑定管理 RUN" in exc.value.message


def test_partial_or_failed_synced_run_is_rejected() -> None:
    svc = _service()
    svc._connection.execute("UPDATE run SET status='failed' WHERE id=3")
    with pytest.raises(ApiError) as exc:
        svc._bind_observation_batch(
            _event(), _batch("batch-obs-2", "RETEST-bbbbbbbbbbbbbbbbbbbb"), cycle_id="observation-2",
        )
    assert exc.value.code == 2041
    assert "尚未完成" in exc.value.message


def test_archive_filters_are_read_only_and_validated() -> None:
    parsed = parse_archive_filters({
        "record_type": "falsified_archive", "benefit_status": "falsified",
        "verdict": "falsified", "target_id": "fastgpt",
        "time_range": "30d", "q": "023",
    })
    assert parsed["record_type"] == "falsified_archive"
    assert parsed["target_id"] == "fastgpt"
    assert parsed["time_range"] == "30d"
    with pytest.raises(ApiError):
        parse_archive_filters({"record_type": "not-a-real-type"})
    with pytest.raises(ApiError):
        parse_archive_filters({"time_range": "forever"})
