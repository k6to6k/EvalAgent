"""P0-1/P1-1: N1 sync failure visibility, exact replay and historical readback.

All tests use a temporary report store, a temporary management DB and a fake
local runner script.  No network, no real probe service and no real
injection/cleanup are involved.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openkb_eval.agent_sync import sync_latest_runs, verify_management_projection
from openkb_eval.evolve.fresh_measurement import FreshMeasurementService
from openkb_eval.evolve.management.common import RequestMeta
from openkb_eval.evolve.management.service import ManagementService
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError

from tests.unit.evolve.test_retest_batch_selection import (
    BASE_BATCH, BASE_RUN, QA, SNAP, _payload, _provider, _store,
)

os.environ.setdefault("OPENKB_EVALAGENT_PROBE_TOKEN", "test-secret")

FAKE_RUNNER = r'''
# capability probe: fg_whitebox OPENKB_EVAL_PROBE_SERVICE_URL --adapter-id --target-id --metric-ids --formal
import argparse, hashlib, json, os, sqlite3, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path
p = argparse.ArgumentParser()
for flag in ("--adapter", "--qa", "--base-url", "--adapter-id", "--target-id", "--trigger-level", "--out", "--store", "--metric-ids"):
    p.add_argument(flag, default="")
p.add_argument("--formal", action="store_true"); p.add_argument("--quiet", action="store_true"); p.add_argument("--no-live", action="store_true")
a = p.parse_args()
out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
marker = out.parent / "fail_once.txt"
if marker.exists() and marker.read_text(encoding="utf-8").strip() == "fail":
    marker.write_text("ok", encoding="utf-8")
    raise SystemExit(1)
if (out.parent / "slow.txt").exists():
    time.sleep(2.5)
now = datetime.now(timezone.utc).isoformat()
bid = uuid.uuid4().hex
run_id = "RUN-20261224-0001"
track = "PUBLIC"
payload = {
  "batch_id": bid,
  "scope": {"task_id": "openkb-eval", "adapter_id": "fg_whitebox", "tested_system": "fastgpt", "track": track},
  "status": "completed", "started_at": now, "finished_at": datetime.now(timezone.utc).isoformat(),
  "results": [{
    "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1", "task_id": "fastgpt",
    "adapter_id": "fg_whitebox", "tested_system": "fastgpt", "track": track, "value": 0.322727,
    "unit": "ratio", "status": "green", "reason": None, "diagnostic_id": None, "record_kind": "formal",
    "confidence_interval": {"lower": 0.26, "upper": 0.39, "level": 0.95},
    "sample": {"valid_count": 220, "total_count": 220},
    "coverage": {"complete": True, "selected_count": 220},
    "qualification": {"reportable": True, "reason": None},
    "datasets": [{"dataset_id": "QA-D1", "version": "ed723a175597a21a", "sampling_strategy": "all", "selected_count": 220}],
    "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1", "trigger_level": "T2", "material_origin": None},
  }],
}
store = Path(a.store); store.parent.mkdir(parents=True, exist_ok=True)
c = sqlite3.connect(store)
c.execute("CREATE TABLE IF NOT EXISTS eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
c.execute("CREATE TABLE IF NOT EXISTS eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
c.execute("CREATE TABLE IF NOT EXISTS report_snapshots (id TEXT PRIMARY KEY, created TEXT NOT NULL, payload TEXT NOT NULL)")
c.execute("INSERT INTO eval_batches VALUES (?,?,?)", (bid, "openkb-eval", json.dumps(payload)))
c.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (bid, run_id))
report = {"id": "R5-" + bid, "type": "R5", "source_batch_ids": [bid], "source_task_ids": [],
          "tested_system": "fastgpt", "adapter_id": "fg_whitebox", "status": "awaiting_agent",
          "title": "fake R5", "summary": {"ok": True}}
c.execute("INSERT INTO report_snapshots VALUES (?,?,?)", ("R5-" + bid, now, json.dumps(report)))
c.commit(); c.close()
qa_sha = hashlib.sha256(Path(a.qa).read_bytes()).hexdigest()
run = {"run_id": run_id, "formal": True, "trigger_level": "T2", "created_at": now,
       "versions": {"embed_model": "bge-base-zh-v1.5", "dim": 768, "probe_version": "1.0.0"},
       "dataset": {"sha256": qa_sha, "n": 751},
       "corpus": {"n_docs": 1618, "n_chunks": 7203, "versionHash": "ec7d57363c7795cb",
                  "indexed_at": now, "overlay_docs": 5, "n_collections": 14},
       "kb": {"name": "fg_whitebox"}}
(out / f"{run_id}.json").write_text(json.dumps(run), encoding="utf-8")
(out / f"{run_id}.cases.jsonl").write_text('{"qid":"q1"}\n{"qid":"q2"}\n', encoding="utf-8")
'''


def _write_runner(tmp_path: Path) -> Path:
    path = tmp_path / "scripts" / "metrics_run_adapter.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FAKE_RUNNER, encoding="utf-8")
    return path


def _make(tmp_path: Path, *, fail_once: bool = False) -> tuple[FreshMeasurementService, ManagementService, ReportStoreRetestProvider]:
    runner = _write_runner(tmp_path)
    provider = _provider(
        tmp_path, formal=True, runner_script=runner, require_system_version=False,
        task_id_prefix="MEASURE",
    )
    management = ManagementService(str(tmp_path / "mgmt.sqlite"))
    service = FreshMeasurementService(provider, management)
    if fail_once:
        out_dir = provider._out_dir("measurement:n1-test-key-1")
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "fail_once.txt").write_text("fail", encoding="utf-8")
    return service, management, provider


def _meta(key: str = "n1-test-key-1") -> RequestMeta:
    return RequestMeta(role="operator", user="Ops1", request_id="req", idempotency_key=key)


def _start(service: FreshMeasurementService, key: str = "n1-test-key-1") -> dict:
    return service.start({}, _meta(key))


def _invocations(provider: ReportStoreRetestProvider, key: str = "n1-test-key-1") -> int:
    path = provider._out_dir(f"measurement:{key}") / "runner_invocations.jsonl"
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def test_n1_sync_failure_is_not_reported_as_complete_and_lookup_repairs(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    conn = management.connection
    conn.execute(
        "CREATE TRIGGER fail_n1_run BEFORE INSERT ON run "
        "BEGIN SELECT RAISE(ABORT, 'simulated run insert failure'); END"
    )
    conn.commit()
    try:
        result = _start(service)
        assert result["status"] == "completed"
        assert result["ledger"]["attempts"] == 1
        assert result["states"]["measurement_scope_complete"] is True
        assert result["states"]["management_sync_complete"] is False
        assert result["management_sync"]["ok"] is False
        assert result["management_sync"]["state"] == "failed"
        assert result["management_sync"]["errors"] == 1
        assert result["management_run"] is None
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        # Reports must not become orphans while the target RUN is absent.
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 0
        assert _invocations(provider) == 1
        calls = _invocations(provider)

        conn.execute("DROP TRIGGER fail_n1_run")
        conn.commit()
        repaired = service.lookup("n1-test-key-1")
        assert repaired["status"] == "completed"
        assert repaired["states"]["management_sync_complete"] is True
        assert repaired["management_sync"]["ok"] is True
        assert repaired["management_sync"]["state"] == "complete"
        assert repaired["management_run"] is not None
        assert repaired["management_run"]["status"] == "completed"
        assert repaired["management_run"]["origin"]["request_id"] == "measurement:n1-test-key-1"
        assert repaired["ledger"]["attempts"] == 1
        assert _invocations(provider) == calls == 1
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
        report = conn.execute("SELECT run_id FROM report").fetchone()
        assert report is not None and report["run_id"] == conn.execute("SELECT id FROM run").fetchone()[0]
        assert verify_management_projection(
            conn, repaired["batch_id"],
            {"request_id": "measurement:n1-test-key-1", "task_id": repaired["task_id"],
             "batch_id": repaired["batch_id"], "run_id": repaired["run_id"]},
        )["consistent"] is True
    finally:
        management.close()


def test_n1_report_failure_is_partial_and_lookup_completes_report_projection(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    conn = management.connection
    conn.execute(
        "CREATE TRIGGER fail_n1_report BEFORE INSERT ON report "
        "BEGIN SELECT RAISE(ABORT, 'simulated report insert failure'); END"
    )
    conn.commit()
    try:
        result = _start(service)
        assert result["status"] == "completed"
        assert result["states"]["measurement_scope_complete"] is True
        assert result["states"]["management_sync_complete"] is False
        assert result["management_sync"]["target_synced"] is True
        assert result["management_sync"]["state"] == "partial"
        assert result["management_sync"]["report_errors"] == 1
        assert result["management_sync"]["reports"]["state"] == "failed"
        assert result["management_sync"]["reports"]["pending"] == 1
        assert result["management_run"] is not None
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 0
        assert _invocations(provider) == 1

        conn.execute("DROP TRIGGER fail_n1_report")
        conn.commit()
        repaired = service.lookup("n1-test-key-1")
        assert repaired["management_sync"]["ok"] is True
        assert repaired["management_sync"]["state"] == "complete"
        assert repaired["management_sync"]["reports"]["state"] == "complete"
        assert conn.execute("SELECT COUNT(*) FROM report").fetchone()[0] == 1
        assert conn.execute("SELECT run_id FROM report").fetchone()[0] == conn.execute(
            "SELECT id FROM run WHERE run_code=?", (repaired["batch_id"],)
        ).fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert _invocations(provider) == 1
    finally:
        management.close()


def test_n1_origin_conflict_does_not_overwrite_and_is_visible(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    conn = management.connection
    try:
        first = _start(service)
        assert first["management_sync"]["ok"] is True
        store = Path(first["management_sync"]["report_store"])
        ctx = {
            "request_id": first["request_id"], "task_id": first["task_id"],
            "batch_id": first["batch_id"], "run_id": first["run_id"],
            "proposal_ref": "measurement:measurement:n1-test-key-1",
            "cycle_id": "observation-2", "purpose": "gain_observation",
            "source_report_store": str(store),
        }
        summary = sync_latest_runs(conn, store, context=ctx)
        assert summary["ok"] is False
        assert summary["state"] == "failed"
        assert summary["errors"] >= 1 and summary["conflicts"] >= 1
        assert summary["conflicts_detail"]
        origin = conn.execute("SELECT * FROM management_run_origin").fetchone()
        assert origin["cycle_id"] == "measurement-window:measurement:n1-test-key-1"
        assert origin["purpose"] == "fresh_measurement"
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1
    finally:
        management.close()


def test_n1_replay_is_flagged_and_never_redispatches(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    try:
        first = _start(service)
        assert first["idempotent_replay"] is False
        assert first["replay"]["action"] == "dispatched"
        assert first["replay"]["dispatched"] is True
        assert first["replay"]["runner_invoked"] is True
        assert _invocations(provider) == 1
        calls = _invocations(provider)

        replay = _start(service)
        assert replay["task_id"] == first["task_id"]
        assert replay["batch_id"] == first["batch_id"]
        assert replay["run_id"] == first["run_id"]
        assert replay["idempotent_replay"] is True
        assert replay["replay"]["action"] == "replayed_completed"
        assert replay["replay"]["dispatched"] is False
        assert replay["replay"]["runner_invoked"] is False
        assert replay["replay"]["no_new_dispatch"] is True
        assert replay["ledger"]["attempts"] == 1
        assert replay["ledger"]["recovery_count"] == 0
        assert _invocations(provider) == calls == 1
        assert replay["management_sync"]["ok"] is True
    finally:
        management.close()


def test_missing_ledger_artifact_recovery_is_distinct_from_idempotent_replay(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    try:
        first = _start(service)
        calls = _invocations(provider)
        conn = sqlite3.connect(str(service.ledger_path))
        conn.execute("DELETE FROM retest_requests WHERE request_id=?", ("measurement:n1-test-key-1",))
        conn.commit(); conn.close()
        recovered = _start(service)
        assert recovered["task_id"] == first["task_id"]
        assert recovered["batch_id"] == first["batch_id"]
        assert recovered["status"] == "completed"
        assert recovered["ledger"]["recovered_from"] == "missing_ledger"
        assert recovered["ledger"]["recovery_count"] == 1
        assert recovered["ledger"]["attempts"] == 0
        assert recovered["idempotent_replay"] is False
        assert recovered["replay"]["action"] == "recovered_from_artifact"
        assert recovered["replay"]["dispatched"] is False
        assert recovered["replay"]["runner_invoked"] is False
        assert _invocations(provider) == calls == 1
        assert recovered["management_sync"]["ok"] is True
    finally:
        management.close()


def test_n1_failure_then_retry_is_not_labeled_idempotent_replay(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path, fail_once=True)
    try:
        with pytest.raises(Exception) as first:
            _start(service)
        assert getattr(first.value, "code", None) == 2042 or "2042" in str(first.value)
        row = service._ledger_row("measurement:n1-test-key-1")
        assert row is not None and row["status"] == "failed" and row["attempts"] == 1
        assert _invocations(provider) == 1

        second = _start(service)
        assert second["status"] == "completed"
        assert second["task_id"] == f"MEASURE-{hashlib.sha256(b'measurement:n1-test-key-1').hexdigest()[:20]}"
        assert second["idempotent_replay"] is False
        assert second["replay"]["action"] == "retry_dispatched"
        assert second["replay"]["dispatched"] is True
        assert second["replay"]["attempts_before"] == 1
        assert second["replay"]["attempts_after"] == 2
        assert second["ledger"]["attempts"] == 2
        assert _invocations(provider) == 2
        assert second["management_sync"]["ok"] is True
    finally:
        management.close()


def test_concurrent_start_joins_running_and_never_runs_twice(tmp_path: Path) -> None:
    runner = _write_runner(tmp_path)
    provider_a = _provider(
        tmp_path, formal=True, runner_script=runner, require_system_version=False,
        task_id_prefix="MEASURE",
    )
    provider_b = _provider(
        tmp_path / "p2", formal=True, runner_script=runner, require_system_version=False,
        task_id_prefix="MEASURE", retests_dir=tmp_path / "retests",
    )
    out_dir = provider_a._out_dir("measurement:n1-concurrent")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "slow.txt").write_text("slow", encoding="utf-8")
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker(provider: ReportStoreRetestProvider, index: int) -> None:
        mgmt = ManagementService(str(tmp_path / f"mgmt-concurrent-{index}.sqlite"))
        service = FreshMeasurementService(provider, mgmt)
        try:
            barrier.wait(timeout=10)
            result = service.start({}, _meta("n1-concurrent"))
            with lock:
                results.append(result)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
        finally:
            mgmt.close()

    threads = [
        threading.Thread(target=worker, args=(provider_a, 0)),
        threading.Thread(target=worker, args=(provider_b, 1)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert len(results) == 2
    assert {r["task_id"] for r in results} == {
        "MEASURE-" + hashlib.sha256(b"measurement:n1-concurrent").hexdigest()[:20]
    }
    assert {r["batch_id"] for r in results} == {results[0]["batch_id"]}
    assert _invocations(provider_a, "n1-concurrent") == 1
    actions = [r["replay"]["action"] for r in results]
    assert actions.count("dispatched") == 1
    # A concurrent joiner may observe the owner's completed artifact before
    # the owner updates the ledger, in which case it legitimately reports
    # recovered_from_artifact rather than joined_*; it still never ran Runner.
    assert any(a in {"joined_running", "joined_completed", "recovered_from_artifact"} for a in actions), actions
    assert all(a in {"dispatched", "joined_running", "joined_completed", "recovered_from_artifact", "replayed_completed"} for a in actions)
    assert sum(1 for r in results if r["replay"]["runner_invoked"]) == 1
    assert all(r["ledger"]["attempts"] == 1 for r in results)
    assert all(r["management_sync"]["ok"] is True for r in results)


def _expire_ledger(service: FreshMeasurementService, key: str, *, days: int = 40) -> None:
    conn = sqlite3.connect(str(service.ledger_path))
    row = conn.execute("SELECT request_json FROM retest_requests WHERE request_id=?", (f"measurement:{key}",)).fetchone()
    assert row is not None
    request = json.loads(row[0])
    old = datetime.now(timezone.utc) - timedelta(days=days)
    request["requested_at"] = old.isoformat()
    request["cycle"]["starts_at"] = (old - timedelta(days=1)).isoformat()
    request["cycle"]["ends_at"] = (old + timedelta(days=2)).isoformat()
    conn.execute("UPDATE retest_requests SET request_json=? WHERE request_id=?", (json.dumps(request), f"measurement:{key}"))
    conn.commit(); conn.close()


def test_completed_request_stays_readable_after_window_expires(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    try:
        first = _start(service)
        _expire_ledger(service, "n1-test-key-1")
        calls = _invocations(provider)
        by_request = service.lookup("n1-test-key-1")
        by_task = service.lookup(first["task_id"])
        for result in (by_request, by_task):
            assert result["status"] == "completed"
            assert result["task_id"] == first["task_id"]
            assert result["batch_id"] == first["batch_id"]
            assert result["readback"]["historical"] is True
            assert result["readback"]["window_active"] is False
            assert result["states"]["historical_readback"] is True
            assert result["idempotent_replay"] is True
            assert result["replay"]["action"] == "read_completed"
            assert result["evidence_available"] is True
            assert _invocations(provider) == calls
        # Replaying the original key after expiry must not dispatch again.
        replay = _start(service)
        assert replay["task_id"] == first["task_id"] and replay["batch_id"] == first["batch_id"]
        assert replay["idempotent_replay"] is True and replay["replay"]["action"] == "replayed_completed"
        assert replay["readback"]["historical"] is True
        assert _invocations(provider) == calls
        assert int(service._ledger_row("measurement:n1-test-key-1")["attempts"]) == 1
        # New dispatch with an expired VerificationRequest is still rejected.
        expired = service._request_from_row(service._ledger_row("measurement:n1-test-key-1"))
        with pytest.raises(ProposalLifecycleError, match="不在有效期内"):
            provider.submit(expired)
    finally:
        management.close()


def test_relocated_request_dir_is_recovered_by_verified_relative_index(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    try:
        first = _start(service)
        calls = _invocations(provider)
        old_root = tmp_path / "retests"
        new_root = tmp_path / "moved_measurements"
        shutil.move(str(old_root), str(new_root))
        # ``_provider`` recreates its own baseline store; drop the old copy so
        # the helper can rebuild it in the new provider instance.
        (tmp_path / "baseline.db").unlink(missing_ok=True)
        moved_provider = _provider(
            tmp_path, formal=True, runner_script=_write_runner(tmp_path),
            require_system_version=False, task_id_prefix="MEASURE",
            retests_dir=new_root,
        )
        moved = FreshMeasurementService(moved_provider, management)
        read = moved.lookup("n1-test-key-1")
        assert read["status"] == "completed"
        assert read["evidence_available"] is True
        assert read["evidence"]["state"] == "relocated"
        assert read["evidence"]["relocated"] is True
        assert str(new_root) in read["evidence"]["resolved_out_dir"]
        assert read["states"]["management_sync_complete"] is True
        assert read["batch_id"] == first["batch_id"]
        assert _invocations(moved_provider) == calls
        # Replay after moving: same task/batch, no Runner call, flagged replay.
        replay = moved.start({}, _meta())
        assert replay["task_id"] == first["task_id"] and replay["batch_id"] == first["batch_id"]
        assert replay["idempotent_replay"] is True
        assert replay["evidence"]["relocated"] is True
        assert _invocations(moved_provider) == calls
    finally:
        management.close()


def test_missing_and_wrong_report_store_are_archive_only_not_substituted(tmp_path: Path) -> None:
    service, management, provider = _make(tmp_path)
    try:
        first = _start(service)
        calls = _invocations(provider)
        request_dir = Path(first["artifacts"]["out_dir"])
        store = request_dir / "report_store.db"
        store.unlink()
        missing = service.lookup("n1-test-key-1")
        assert missing["status"] == "completed"
        assert missing["task_id"] == first["task_id"] and missing["batch_id"] == first["batch_id"]
        assert missing["evidence_available"] is False
        assert missing["evidence"]["state"] == "missing"
        assert missing["states"]["measurement_scope_complete"] is False
        assert missing["states"]["management_sync_complete"] is True  # existing projection still verified
        assert missing["states"]["evidence_available"] is False
        assert missing["metrics"] == [] and missing["eval_handoff"] is None
        assert "原始报告" in " ".join(missing.get("measurement_scope_reasons") or [])
        assert _invocations(provider) == calls
        # Replay of an archive-only completed request still never dispatches.
        replay = _start(service)
        assert replay["idempotent_replay"] is True
        assert replay["replay"]["action"] == "replayed_completed"
        assert _invocations(provider) == calls

        # Put a *different* batch's report store at the ledger path: must not be used.
        other = tmp_path / "other.db"
        _store(other, [("RUN-OTHER-0001", "other-batch-000000000000000000000001",
                        _payload("RUN-OTHER-0001", "other-batch-000000000000000000000001", status="completed"))])
        shutil.copy2(other, store)
        wrong = service.lookup("n1-test-key-1")
        assert wrong["evidence_available"] is False
        assert wrong["evidence"]["state"] == "identity_mismatch"
        assert wrong["batch_id"] == first["batch_id"]
        assert wrong["metrics"] == []
        assert _invocations(provider) == calls
    finally:
        management.close()


def test_scoped_sync_only_projects_target_batch_and_never_assigns_other_tracks(tmp_path: Path) -> None:
    """A request store may hold PRIVATE and a second PUBLIC batch; only the
    ledger-selected batch may inherit this request/task/cycle/purpose."""
    management = ManagementService(str(tmp_path / "mgmt.sqlite"))
    store = tmp_path / "report_store.db"
    target = _payload("RUN-20261224-0001", "public-target-000000000000000001", status="completed")
    private = _payload("RUN-20261224-0001", "private-other-000000000000000002",
                       status="completed", track="PRIVATE", value=0.1)
    second = _payload("RUN-20261224-0002", "public-second-000000000000000003",
                      status="completed", value=0.9)
    _store(store, [
        ("RUN-20261224-0001", "public-target-000000000000000001", target),
        ("RUN-20261224-0001", "private-other-000000000000000002", private),
        ("RUN-20261224-0002", "public-second-000000000000000003", second),
    ])
    context = {
        "request_id": "retest:scope-test", "task_id": "RETEST-" + "a" * 20,
        "batch_id": "public-target-000000000000000001", "run_id": "RUN-20261224-0001",
        "proposal_ref": "proposal:scope-test", "cycle_id": "observation-1",
        "purpose": "gain_observation", "source_report_store": str(store),
    }
    try:
        summary = sync_latest_runs(management.connection, store, context=context)
        assert summary["ok"] is True and summary["target_synced"] is True
        assert summary["runs"] == 1 and summary["skipped"] == 0
        codes = [row[0] for row in management.connection.execute("SELECT run_code FROM run ORDER BY id")]
        assert codes == ["public-target-000000000000000001"]
        runs = management.connection.execute("SELECT COUNT(*) FROM run").fetchone()[0]
        metas = management.connection.execute("SELECT COUNT(*) FROM management_run_meta").fetchone()[0]
        origins = management.connection.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0]
        assert (runs, metas, origins) == (1, 1, 1)
        origin = management.connection.execute("SELECT * FROM management_run_origin").fetchone()
        assert origin["batch_id"] == "public-target-000000000000000001"
        assert origin["request_id"] == "retest:scope-test"
        assert origin["task_id"] == "RETEST-" + "a" * 20
        assert origin["proposal_ref"] == "proposal:scope-test"
        assert origin["cycle_id"] == "observation-1"
        assert origin["purpose"] == "gain_observation"

        # Same batch with a different cycle must conflict, not rewrite origin.
        changed = dict(context, cycle_id="observation-2", task_id="RETEST-" + "b" * 20)
        conflict = sync_latest_runs(management.connection, store, context=changed)
        assert conflict["ok"] is False and conflict["state"] == "failed"
        assert conflict["conflicts"] >= 1 and conflict["conflicts_detail"]
        origin_after = management.connection.execute("SELECT * FROM management_run_origin").fetchone()
        assert origin_after["cycle_id"] == "observation-1"
        assert origin_after["task_id"] == "RETEST-" + "a" * 20
        assert management.connection.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
        assert management.connection.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 1

        # Historical context-free full import is preserved: it may add the other
        # batches, but never assigns them the request's source.
        full = sync_latest_runs(management.connection, store)
        assert full["errors"] == 0 and full["report_errors"] == 0
        codes = [row[0] for row in management.connection.execute("SELECT run_code FROM run ORDER BY id")]
        assert set(codes) == {
            "public-target-000000000000000001",
            "private-other-000000000000000002",
            "public-second-000000000000000003",
        }
        origin_codes = [row[0] for row in management.connection.execute(
            "SELECT o.batch_id FROM management_run_origin o JOIN run r ON r.id=o.run_id ORDER BY r.id"
        )]
        assert origin_codes == ["public-target-000000000000000001"]
    finally:
        management.close()


def test_legacy_run_without_origin_is_backfilled_but_conflicting_meta_is_rejected(tmp_path: Path) -> None:
    management = ManagementService(str(tmp_path / "mgmt.sqlite"))
    store = tmp_path / "report_store.db"
    batch = "legacy-batch-000000000000000001"
    _store(store, [("RUN-LEGACY-0001", batch, _payload("RUN-LEGACY-0001", batch, status="completed"))])
    conn = management.connection
    context = {
        "request_id": "measurement:legacy", "task_id": "MEASURE-LEGACY",
        "batch_id": batch, "run_id": "RUN-LEGACY-0001",
        "proposal_ref": "measurement:measurement:legacy",
        "cycle_id": "measurement-window:measurement:legacy",
        "purpose": "fresh_measurement", "source_report_store": str(store),
    }
    try:
        # Historical full import creates the run + sync meta but no origin.
        legacy = sync_latest_runs(conn, store)
        assert legacy["errors"] == 0
        run_row = conn.execute("SELECT id FROM run WHERE run_code=?", (batch,)).fetchone()
        assert run_row is not None
        origin_table = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='management_run_origin'"
        ).fetchone()[0]
        if origin_table:
            assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 0
        summary = sync_latest_runs(conn, store, context=context)
        assert summary["ok"] is True and summary["target_synced"] is True
        assert summary["errors"] == 0
        meta = conn.execute("SELECT * FROM management_run_meta WHERE run_id=?", (int(run_row[0]),)).fetchone()
        origin = conn.execute("SELECT * FROM management_run_origin WHERE run_id=?", (int(run_row[0]),)).fetchone()
        assert meta is not None and meta["request_id"] == f"sync-report-store:{batch}"
        assert origin is not None and origin["purpose"] == "fresh_measurement"

        # A different legacy record whose meta names another request is a
        # conflict: no origin is invented and the existing meta is preserved.
        other_batch = "legacy-batch-000000000000000002"
        store2 = tmp_path / "report_store2.db"
        _store(store2, [
            ("RUN-LEGACY-0001", batch, _payload("RUN-LEGACY-0001", batch, status="completed")),
            ("RUN-LEGACY-0002", other_batch, _payload("RUN-LEGACY-0002", other_batch, status="completed")),
        ])
        legacy2 = sync_latest_runs(conn, store2)
        assert legacy2["errors"] == 0
        run_id = conn.execute("SELECT id FROM run WHERE run_code=?", (other_batch,)).fetchone()
        assert run_id is not None
        conn.execute(
            "UPDATE management_run_meta SET request_id='some-other-request' WHERE run_id=?",
            (int(run_id[0]),),
        )
        conn.commit()
        other_context = dict(
            context, batch_id=other_batch, request_id="measurement:other",
            run_id="RUN-LEGACY-0002",
            source_report_store=str(store2),
        )
        conflict = sync_latest_runs(conn, store2, context=other_context)
        assert conflict["ok"] is False and conflict["conflicts"] >= 1
        assert conn.execute(
            "SELECT COUNT(*) FROM management_run_origin WHERE run_id=?", (int(run_id[0]),),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT request_id FROM management_run_meta WHERE run_id=?", (int(run_id[0]),),
        ).fetchone()[0] == "some-other-request"
    finally:
        management.close()
