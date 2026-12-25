"""N2: auto-sync a completed request's report store into management + binding."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from openkb_eval import agent_sync
from openkb_eval.evolve.management.common import ApiError
from openkb_eval.evolve.management.service import ManagementService
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator
from openkb_eval.evolve.verification_metric import (
    RetestBinding, VerificationCycle, VerificationRequest,
)

RUN = "RUN-20261223-0100"
BATCH = "batch-auto-sync-1"
TASK = "RETEST-auto-sync-1"


def _payload(*, status: str = "completed", track: str = "PUBLIC", value: float = 0.9) -> dict:
    return {
        "batch_id": BATCH,
        "scope": {"task_id": "openkb-eval", "adapter_id": "fg_whitebox",
                  "tested_system": "fastgpt", "track": track},
        "status": status, "started_at": "2026-12-23T12:00:00+00:00",
        "finished_at": "2026-12-23T12:01:00+00:00",
        "results": [{
            "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
            "task_id": "fastgpt", "adapter_id": "fg_whitebox", "tested_system": "fastgpt",
            "track": track, "value": value, "unit": "ratio", "status": "green",
            "reason": None, "diagnostic_id": None, "record_kind": "formal",
            "confidence_interval": {"lower": value - 0.01, "upper": min(value + 0.01, 1.0)},
            "sample": {"valid_count": 220, "total_count": 220},
            "coverage": {"complete": True, "selected_count": 220},
            "qualification": {"reportable": True, "reason": None},
            "datasets": [{"dataset_id": "QA-D1", "version": "ed723a175597a21a",
                          "sampling_strategy": "all", "selected_count": 220}],
            "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                           "trigger_level": "T2", "material_origin": None},
        }],
    }


def _report_store(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
    conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (BATCH, "openkb-eval", json.dumps(payload)))
    conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (BATCH, RUN))
    conn.commit()
    conn.close()


def _request(cycle_id: str = "observation-1") -> VerificationRequest:
    now = datetime.now(timezone.utc)
    return VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:auto-sync", cycle_id=cycle_id, request_id="retest:auto-sync"),
        cycle=VerificationCycle(cycle_id=cycle_id, starts_at=now.replace(year=2026, month=12, day=23),
                                ends_at=now.replace(year=2027, month=1, day=23)),
        requested_at=now.replace(year=2026, month=12, day=23),
        scope={"target_id": "fastgpt", "adapter_id": "fg_whitebox", "track": "PUBLIC",
               "datasets": [{"dataset_id": "QA-D1", "dataset_version": "ed723a175597a21a"}],
               "sampling_ref": "all"},
        system_version="unverified:fastgpt-effective-version-unavailable",
        source_task_id="RUN-20261220-0002",
        source_batch_id="e5bc16dffc724ff7930a2324bbb1a8c6",
        metric_versions={"recall_in_domain": "registry-v1:policy-v1"}, is_mock=False,
    )


class _Provider:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def read_baseline(self, task_id: str, batch_id: str):
        return None

    def submit(self, request):
        return TASK

    def lookup(self, request):
        return SimpleNamespace(task_id=TASK, batch_id=BATCH)

    def report_store_path_for(self, request_id: str) -> Path:
        return self.out_dir / request_id.replace(":", "_") / "report_store.db"


def _management(tmp_path: Path, payload: dict):
    svc = ManagementService(str(tmp_path / "mgmt.sqlite"))
    out_dir = tmp_path / "requests" / "retest_auto-sync"
    _report_store(out_dir / "report_store.db", payload)

    class _ProviderAt(_Provider):
        def report_store_path_for(self, request_id: str) -> Path:
            return out_dir / "report_store.db"

    coord = RollbackRetestCoordinator(
        svc, _ProviderAt(tmp_path), auto_sync_reports=True,
    )
    return svc, coord, out_dir


def test_auto_sync_registers_source_cycle_purpose_and_completed_run(tmp_path: Path) -> None:
    svc, coord, _out = _management(tmp_path, _payload(status="completed"))
    try:
        batch = coord._lookup(_request())
        assert batch is not None and batch.batch_id == BATCH
        conn = svc.connection
        run = conn.execute("SELECT * FROM run WHERE run_code=?", (BATCH,)).fetchone()
        assert run is not None and run["status"] == "completed"
        meta = conn.execute("SELECT * FROM management_run_meta WHERE run_id=?", (int(run["id"]),)).fetchone()
        assert meta["request_id"] == f"sync-report-store:{BATCH}"
        origin = conn.execute("SELECT * FROM management_run_origin WHERE run_id=?", (int(run["id"]),)).fetchone()
        assert origin["request_id"] == "retest:auto-sync"
        assert origin["task_id"] == TASK
        assert origin["proposal_ref"] == "proposal:auto-sync"
        assert origin["cycle_id"] == "observation-1"
        assert origin["purpose"] == "gain_observation"
        assert origin["source_report_store"].endswith("report_store.db")
        assert len(coord.report_syncs) == 1
        # Idempotent replay: second lookup does not duplicate run/origin.
        coord._lookup(_request())
        assert conn.execute("SELECT COUNT(*) FROM run WHERE run_code=?", (BATCH,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin WHERE run_id=?", (int(run["id"]),)).fetchone()[0] == 1
        # Positive binding of the synced completed RUN.
        event = {"id": 100, "run_id": 999, "adapter_id": int(run["adapter_id"]), "target_id": "fastgpt"}
        bound = svc._bind_observation_batch(
            event,
            {"batch_id": BATCH, "task_id": TASK, "metrics": [{
                "metric_id": "recall_in_domain",
                "result_ref": f"report-store://{BATCH}/recall_in_domain?run={RUN}&task={TASK}",
            }]},
            cycle_id="observation-1",
        )
        assert bound["run_id"] == int(run["id"])
        assert bound["source"] == "management_run_meta.request_id"
    finally:
        svc.close()


def test_partial_batch_is_synced_faithfully_but_still_rejected_for_closeout(tmp_path: Path) -> None:
    svc, coord, _out = _management(tmp_path, _payload(status="partial", value=0.4))
    try:
        assert coord._lookup(_request()) is not None
        run = svc.connection.execute("SELECT * FROM run WHERE run_code=?", (BATCH,)).fetchone()
        assert run is not None and run["status"] == "partial"
        with pytest.raises(ApiError) as exc:
            svc._bind_observation_batch(
                {"id": 100, "run_id": 999, "adapter_id": int(run["adapter_id"]), "target_id": "fastgpt"},
                {"batch_id": BATCH, "task_id": TASK, "metrics": [{
                    "metric_id": "recall_in_domain",
                    "result_ref": f"report-store://{BATCH}/recall_in_domain?run={RUN}&task={TASK}",
                }]},
                cycle_id="observation-1",
            )
        assert exc.value.code == 2041
        assert "尚未完成" in exc.value.message
    finally:
        svc.close()


def test_auto_sync_fails_closed_when_request_report_store_missing(tmp_path: Path) -> None:
    svc = ManagementService(str(tmp_path / "mgmt.sqlite"))
    try:
        coord = RollbackRetestCoordinator(svc, _Provider(tmp_path / "absent"), auto_sync_reports=True)
        with pytest.raises(ProposalLifecycleError, match="自动同步找不到本请求的独立报告库"):
            coord._lookup(_request())
        assert svc.connection.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
    finally:
        svc.close()


def test_auto_sync_registers_rollback_recovery_purpose(tmp_path: Path) -> None:
    svc, coord, _out = _management(tmp_path, _payload(status="completed", value=0.8))
    try:
        assert coord._lookup(_request("rollback:proposal-event:e8d14c1e")) is not None
        row = svc.connection.execute("SELECT * FROM management_run_origin").fetchone()
        assert row is not None and row["purpose"] == "rollback_recovery"
        assert row["cycle_id"] == "rollback:proposal-event:e8d14c1e"
        assert row["request_id"] == "retest:auto-sync"
    finally:
        svc.close()


def test_auto_sync_after_interruption_replays_and_completes_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulated crash before projection: retry/restart re-syncs same request once."""
    svc, coord, _out = _management(tmp_path, _payload(status="completed"))
    real_sync = agent_sync.sync_latest_runs
    calls = {"n": 0}

    def flaky_sync(connection, report_store, *, context=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated interruption before management projection")
        return real_sync(connection, report_store, context=context)

    monkeypatch.setattr(agent_sync, "sync_latest_runs", flaky_sync)
    try:
        with pytest.raises(ProposalLifecycleError, match="本请求报告库同步管理库失败"):
            coord._lookup(_request())
        assert svc.connection.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 0
        # Retry / restart: same request re-reads the completed batch and re-syncs.
        batch = coord._lookup(_request())
        assert batch is not None and batch.batch_id == BATCH
        run = svc.connection.execute("SELECT * FROM run WHERE run_code=?", (BATCH,)).fetchone()
        assert run is not None and run["status"] == "completed"
        origin = svc.connection.execute("SELECT * FROM management_run_origin").fetchone()
        assert origin is not None and origin["request_id"] == "retest:auto-sync"
        assert origin["purpose"] == "gain_observation"
        assert calls["n"] == 2 and len(coord.report_syncs) == 1
        # Projection was repaired once; binding still resolves to the synced RUN.
        event = {"id": 100, "run_id": 999, "adapter_id": int(run["adapter_id"]), "target_id": "fastgpt"}
        bound = svc._bind_observation_batch(
            event,
            {"batch_id": BATCH, "task_id": TASK, "metrics": [{
                "metric_id": "recall_in_domain",
                "result_ref": f"report-store://{BATCH}/recall_in_domain?run={RUN}&task={TASK}",
            }]},
            cycle_id="observation-1",
        )
        assert bound["run_id"] == int(run["id"]) and bound["source"] == "management_run_meta.request_id"
    finally:
        svc.close()
