"""N2 isolated two-cycle lab: real Runner contract + ledger + auto-sync + binding.

Uses the repo's real ReportStoreRetestProvider / RollbackRetestCoordinator /
agent_sync, with a *fake runnable runner* that writes a real report-store
batch (no network, clearly local lab only).  Both cycles reuse the same local
``RUN-20261223-0001`` string, while management must keep two distinct RUNs via
the synced batch relation and bind each observation cycle correctly.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import ProposalStatus
from openkb_eval.evolve.management.service import ManagementService
from openkb_eval.evolve.report_store_retest import ReportStoreRetestProvider
from openkb_eval.evolve.rollback_retest import RollbackRetestCoordinator

from tests.unit.evolve.test_rollback_retest import _formal, _gain_policy, _seed_applied

ROOT = Path(__file__).resolve().parents[2]
QA = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED" / "qa.jsonl"
DATASET_VERSION = hashlib.sha256(QA.read_bytes()).hexdigest()[:16]
TARGET = "s4_candidates"
ADAPTER = "httpjson"
TRACK = "PRIVATE"
BASELINE_RUN = "RUN-20261220-0001"
BASELINE_BATCH = "88c8c30811634344944808f049644989"
LOCAL_RUN = "RUN-20261223-0001"
BASELINE_SYSTEM_VERSION = "sha256:before"
CURRENT_SYSTEM_VERSION = "sha256:after"


def _baseline_payload() -> dict:
    return {
        "batch_id": BASELINE_BATCH,
        "scope": {"task_id": "openkb-eval", "adapter_id": ADAPTER,
                  "tested_system": TARGET, "track": TRACK},
        "status": "completed", "started_at": "2026-12-20T11:53:44+00:00",
        "finished_at": "2026-12-20T12:01:02+00:00",
        "results": [{
            "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
            "task_id": TARGET, "adapter_id": ADAPTER, "tested_system": TARGET,
            "track": TRACK, "value": 0.80, "unit": "ratio", "status": "red",
            "reason": None, "diagnostic_id": None, "record_kind": "formal",
            "confidence_interval": {"lower": 0.75, "upper": 0.85},
            "sample": {"valid_count": 220, "total_count": 220},
            "coverage": {"complete": True, "selected_count": 220},
            "qualification": {"reportable": True, "reason": None},
            "datasets": [{"dataset_id": "QA-D1", "version": DATASET_VERSION,
                          "sampling_strategy": "all", "selected_count": 220}],
            "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1",
                           "trigger_level": "T2", "material_origin": None,
                           "system_version": BASELINE_SYSTEM_VERSION},
        }],
    }


def _write_store(path: Path, run_id: str, batch_id: str, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
    conn.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "openkb-eval", json.dumps(payload)))
    conn.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id))
    conn.commit()
    conn.close()


FAKE_RUNNER = r'''
# capability probe: fg_whitebox OPENKB_EVAL_PROBE_SERVICE_URL --adapter-id --target-id --metric-ids
import argparse, hashlib, json, os, sqlite3, time, uuid
from datetime import datetime, timezone
from pathlib import Path
p = argparse.ArgumentParser()
for flag in ("--adapter", "--qa", "--base-url", "--adapter-id", "--target-id", "--trigger-level", "--out", "--store", "--metric-ids"):
    p.add_argument(flag, default="")
p.add_argument("--formal", action="store_true"); p.add_argument("--quiet", action="store_true"); p.add_argument("--no-live", action="store_true")
a = p.parse_args()
now = datetime.now(timezone.utc).isoformat()
batch_id = uuid.uuid4().hex
run_id = "RUN-20261223-0001"  # intentionally same local RUN id in both cycles
DEFAULT_VAL = 0.96
val = DEFAULT_VAL
payload = {
  "batch_id": batch_id,
  "scope": {"task_id": "openkb-eval", "adapter_id": "httpjson", "tested_system": "s4_candidates", "track": "PRIVATE"},
  "status": "completed", "started_at": now, "finished_at": datetime.now(timezone.utc).isoformat(),
  "results": [{
    "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1", "task_id": "s4_candidates",
    "adapter_id": "httpjson", "tested_system": "s4_candidates", "track": "PRIVATE", "value": val,
    "unit": "ratio", "status": "green" if val >= 0.9 else "red", "reason": None, "diagnostic_id": None,
    "record_kind": "formal", "confidence_interval": {"lower": max(0.0, val - 0.05), "upper": min(1.0, val + 0.05)},
    "sample": {"valid_count": 220, "total_count": 220}, "coverage": {"complete": True, "selected_count": 220},
    "qualification": {"reportable": True, "reason": None},
    "datasets": [{"dataset_id": "QA-D1", "version": "ed723a175597a21a", "sampling_strategy": "all", "selected_count": 220}],
    "provenance": {"registry_version": "registry-v1", "scoring_version": "policy-v1", "trigger_level": "T2",
                   "material_origin": None, "system_version": os.environ.get("OPENKB_EVAL_TARGET_VERSION")},
  }],
}
store = Path(a.store); store.parent.mkdir(parents=True, exist_ok=True)
c = sqlite3.connect(store)
c.execute("CREATE TABLE IF NOT EXISTS eval_batches (batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL)")
c.execute("CREATE TABLE IF NOT EXISTS eval_batch_runs (batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL)")
c.execute("INSERT INTO eval_batches VALUES (?,?,?)", (batch_id, "openkb-eval", json.dumps(payload)))
c.execute("INSERT INTO eval_batch_runs VALUES (?,?)", (batch_id, run_id)); c.commit(); c.close()
out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
(out / f"{run_id}.json").write_text(json.dumps({"run_id": run_id, "batch_ids": [batch_id], "metrics": []}), encoding="utf-8")
'''


def _provider(tmp_path: Path, lab_value: str = "0.96") -> ReportStoreRetestProvider:
    baseline = tmp_path / "baseline.db"
    _write_store(baseline, BASELINE_RUN, BASELINE_BATCH, _baseline_payload())
    runner = tmp_path / "runner_root" / "scripts" / "metrics_run_adapter.py"
    runner.parent.mkdir(parents=True)
    runner.write_text(FAKE_RUNNER.replace("DEFAULT_VAL = 0.96", f"DEFAULT_VAL = {lab_value}"), encoding="utf-8")
    return ReportStoreRetestProvider(
        baseline_store=baseline, baseline_task_id=BASELINE_RUN, baseline_batch_id=BASELINE_BATCH,
        baseline_system_version=BASELINE_SYSTEM_VERSION,
        current_version=lambda: CURRENT_SYSTEM_VERSION,
        current_version_is_live=True, dependency_root=tmp_path, base_url="http://127.0.0.1:8110",
        qa_path=QA, dataset_id="QA-D1", dataset_version=DATASET_VERSION, target_id=TARGET,
        adapter_id=ADAPTER, track=TRACK, metric_ids=("recall_in_domain",),
        retests_dir=tmp_path / "retests", runner_script=runner, runner_identity="flags",
        formal=True, transport="fg_whitebox", timeout_s=60, prefix="s4_candidates",
        runner_metric_ids=("recall_in_domain",), task_id_prefix="RETEST",
    )


@pytest.mark.parametrize(
    ("lab_value", "expected_status", "expected_verdict"),
    [("0.96", "CONFIRMED", "gain_confirmed"), ("0.805", "EXPIRED", "falsified")],
)
def test_two_gain_cycles_same_local_run_auto_sync_and_bind_distinct_management_runs(
    tmp_path: Path, lab_value: str,
    expected_status: str, expected_verdict: str,
) -> None:
    conn, store, _ = _formal(tmp_path)
    conn.row_factory = sqlite3.Row
    svc = ManagementService(str(tmp_path / "formal.sqlite"))
    try:
        ref, _ = _seed_applied(conn, store, tmp_path)
        provider = _provider(tmp_path, lab_value=lab_value)
        coordinator = RollbackRetestCoordinator(
            store, provider, gain_policy=_gain_policy(), gain_period=timedelta(seconds=0.7),
            gain_actor_id="scheduler", auto_sync_reports=True,
        )
        first = coordinator.start_gain_observation(ref)
        assert first["state"] == "PENDING" and len(first["observations"]) == 1
        time.sleep(0.85)
        second = coordinator.advance_gain_observation(ref)
        assert second["state"] == "PENDING" and len(second["observations"]) == 2
        time.sleep(0.85)
        final = coordinator.advance_gain_observation(ref)
        assert final["state"] == "ARCHIVED" and final["status"] == expected_status
        assert store.get(ref).status is ProposalStatus(expected_status)
        assert len(coordinator.report_syncs) == 2

        runs = conn.execute(
            "SELECT r.id, r.run_code, r.status, r.adapter_id, o.cycle_id, o.purpose, o.request_id, o.task_id, "
            "o.source_report_store, m.request_id AS meta_request FROM run r "
            "JOIN management_run_origin o ON o.run_id = r.id "
            "JOIN management_run_meta m ON m.run_id = r.id ORDER BY r.id",
        ).fetchall()
        assert len(runs) == 2
        assert {str(r["status"]) for r in runs} == {"completed"}
        assert {str(r["cycle_id"]) for r in runs} == {"observation-1", "observation-2"}
        assert {str(r["purpose"]) for r in runs} == {"gain_observation"}
        assert all(str(r["request_id"]).startswith("retest:") for r in runs)
        assert all(str(r["meta_request"]) == f"sync-report-store:{r['run_code']}" for r in runs)
        assert len({str(r["run_code"]) for r in runs}) == 2
        assert len({str(r["task_id"]) for r in runs}) == 2
        assert len({str(r["source_report_store"]) for r in runs}) == 2

        # Both independent report stores used the SAME local RUN id; management
        # resolves each batch to a distinct management RUN and each observation
        # cycle binds its own management RUN (no overwrite).
        event_row = conn.execute("SELECT id FROM event LIMIT 1").fetchone()
        bound = []
        for row in runs:
            ledger = sqlite3.connect(str(provider.ledger_path)); ledger.row_factory = sqlite3.Row
            reqrow = ledger.execute(
                "SELECT batch_id, run_id, task_id FROM retest_requests WHERE task_id=?",
                (str(row["task_id"]),),
            ).fetchone()
            ledger.close()
            assert reqrow is not None and str(reqrow["run_id"]) == LOCAL_RUN
            batch = {
                "batch_id": str(reqrow["batch_id"]), "task_id": str(reqrow["task_id"]),
                "metrics": [{"metric_id": "recall_in_domain",
                             "result_ref": f"report-store://{reqrow['batch_id']}/recall_in_domain?run={LOCAL_RUN}&task={reqrow['task_id']}"}],
            }
            event = {"id": int(event_row["id"]), "run_id": 999, "adapter_id": int(row["adapter_id"]), "target_id": TARGET}
            out = svc._bind_observation_batch(event, batch, cycle_id=str(row["cycle_id"]))
            assert out["run_id"] == int(row["id"])
            assert out["locator_run"] == LOCAL_RUN
            assert out["source"] == "management_run_meta.request_id"
            bound.append(out)
        assert len({item["run_id"] for item in bound}) == 2
        assert [item["cycle_id"] for item in bound] == ["observation-1", "observation-2"]
        # Confirm archive row exists; replay does not duplicate provider calls/runs.
        archive = conn.execute("SELECT verdict FROM evolution_archive").fetchall()
        assert [str(a[0]) for a in archive] == [expected_verdict]
        replay = coordinator.advance_gain_observation(ref)
        assert replay["state"] == "ARCHIVED"
        assert conn.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM management_run_origin").fetchone()[0] == 2
    finally:
        svc.close()
        conn.close()
