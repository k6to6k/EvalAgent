"""Integration checks for the EvalAgent code merged into the latest project."""

from __future__ import annotations

import importlib
import json
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openkb_eval.agent_api import mount_agent_api
from openkb_eval.agent_sync import sync_latest_runs
from openkb_eval.evolve.management.service import ManagementService


def test_agent_management_api_is_mounted_under_api_v1(tmp_path):
    app = FastAPI()
    mount_agent_api(app, tmp_path / "agent_management.sqlite3")
    client = TestClient(app)

    for path in ("/api/v1/runs", "/api/v1/events", "/api/v1/change-requests"):
        response = client.get(path, headers={"X-Role": "viewer"})
        assert response.status_code == 200, (path, response.text)
        payload = response.json()
        assert payload["code"] == 0
        assert payload["data"]["items"] == []


def test_agent_evolve_modules_import_against_latest_package():
    for name in (
        "openkb_eval.evolve.demo",
        "openkb_eval.evolve.live_services",
        "openkb_eval.evolve.management.http",
        "openkb_eval.agent_core.models",
    ):
        assert importlib.import_module(name) is not None


def test_latest_report_store_syncs_into_management_runs_and_reports(tmp_path):
    report_store = tmp_path / "report_store.db"
    source = sqlite3.connect(report_store)
    source.execute("CREATE TABLE eval_batches (batch_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    source.execute(
        "CREATE TABLE report_snapshots "
        "(id TEXT PRIMARY KEY, created TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    batch = {
        "scope": {
            "task_id": "test-task",
            "adapter_id": "test-adapter",
            "tested_system": "test-system",
            "track": "PUBLIC",
        },
        "capability": {"mode": "whitebox", "probe_version": "1.0.0", "probes": []},
        "status": "completed",
        "started_at": "2026-12-16T01:00:00+00:00",
        "finished_at": "2026-12-16T01:00:05+00:00",
        "results": [
            {
                "metric_id": "recall_in_domain",
                "value": 0.5,
                "unit": "ratio",
                "status": "observation",
                "reason": "smoke",
                "confidence_interval": {"lower": 0.1, "upper": 0.9, "level": 0.95},
                "sample": {"valid_count": 4, "excluded_count": 0},
                "datasets": [
                    {"dataset_id": "QA-D1", "version": "v1", "selected_count": 4}
                ],
                "track": "PUBLIC",
                "provenance": {"trigger_level": "T2"},
            }
        ],
    }
    source.execute(
        "INSERT INTO eval_batches VALUES (?, ?)",
        ("batch-1", json.dumps(batch, ensure_ascii=False)),
    )
    report = {
        "type": "R2",
        "title": "周报",
        "tested_system": "test-system",
        "adapter_id": "test-adapter",
        "status": "generated",
        "summary": "smoke report",
        "period_start": "2026-12-14T00:00:00+08:00",
        "period_end": "2026-12-21T00:00:00+08:00",
        "source_batch_ids": ["batch-1"],
    }
    source.execute(
        "INSERT INTO report_snapshots VALUES (?, ?, ?)",
        ("R2-smoke", "2026-12-16T01:00:06+00:00", json.dumps(report, ensure_ascii=False)),
    )
    source.commit()
    source.close()

    service = ManagementService(tmp_path / "agent_management.sqlite3")
    first = sync_latest_runs(service.connection, report_store)
    second = sync_latest_runs(service.connection, report_store)
    assert first["runs"] == 1
    assert first["metrics"] == 1
    assert first["reports"] == 1
    assert first["errors"] == first["report_errors"] == 0
    assert second["runs"] == 0
    assert second["reports"] == 0
    assert service.connection.execute("SELECT count(*) FROM run").fetchone()[0] == 1
    assert service.connection.execute("SELECT count(*) FROM report").fetchone()[0] == 1
    assert service.connection.execute("SELECT count(*) FROM run_metric").fetchone()[0] == 1
    service.close()
