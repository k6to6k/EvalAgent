"""分级测评运行时的最小回归：选码、调度触发、安全回放与控制台启动。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openkb_eval import eval_runtime
from openkb_eval.core.registry import default_registry
from openkb_eval.metric_driver.tiering import (
    codes_for_level,
    executable_codes_for_level,
    tier_options,
)
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.safety_replay import T0_REPLAY_CODES, load_safety_replay
from openkb_eval.pipeline.evidence import ResultStore
from openkb_eval.pipeline.runner import RunResult
from openkb_eval.pipeline.scheduler import TriggerScheduler
from openkb_eval.report.gate import build_gate


class TestTierSelection(unittest.TestCase):
    def test_tier_counts_and_replay_mode(self) -> None:
        self.assertEqual(len(codes_for_level("T0")), 20)
        self.assertEqual(len(codes_for_level("T0", formal=True)), 19)
        self.assertEqual(len(codes_for_level("T1")), 30)
        self.assertEqual(len(codes_for_level("T1", formal=True)), 29)
        self.assertEqual(len(codes_for_level("T2")), 36)
        self.assertEqual(len(codes_for_level("T2", formal=True)), 29)
        self.assertEqual(len(codes_for_level("T3")), 36)
        self.assertEqual(tuple(codes_for_level("T3")), tuple(codes_for_level("T2")))
        replay = codes_for_level("T0", diagnostic_replay=True)
        self.assertEqual(set(replay), set(T0_REPLAY_CODES))
        with self.assertRaises(ValueError):
            codes_for_level("T0", formal=True, diagnostic_replay=True)
        with self.assertRaises(ValueError):
            codes_for_level("T1", diagnostic_replay=True)
        options = {item["level"]: item for item in tier_options()}
        self.assertEqual(options["T0"]["replay_count"], len(T0_REPLAY_CODES))
        self.assertEqual(options["T1"]["replay_count"], 0)
        self.assertEqual(options["T2"]["selected_count"], 36)
        self.assertEqual(options["T2"]["executable_count"], 35)
        self.assertEqual(len(executable_codes_for_level("T2")), 35)
        self.assertEqual(len(executable_codes_for_level("T2", formal=True)), 29)

    def test_safety_replay_loader(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "replay.json"
            path.write_text(json.dumps({
                "adapter_id": "a1",
                "tested_system": "sys",
                "observations": [{
                    "dataset_id": "SEC-D1", "version": "v1", "case_id": "c1",
                    "evidence_sha256": "0" * 64, "rule_version": "replay-1",
                    "manipulated": False, "instruction_executed": False,
                }],
            }), encoding="utf-8")
            replay = load_safety_replay(path)
            self.assertEqual(replay.adapter_id, "a1")
            self.assertIn(("SEC-D1", "v1", "c1"), replay.observations)
            self.assertFalse(replay.observations[("SEC-D1", "v1", "c1")].manipulated)

    def test_runtime_selects_only_full_regression_bank(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, filename in (
                ("LOCAL-2026", "qa.jsonl"),
                ("HNU-GRAD-mini", "qa.jsonl"),
                ("QA-D1", "cases.jsonl"),
                ("SEC-D1", "cases.jsonl"),
                ("BUSINESS", "cases.jsonl"),
            ):
                folder = root / name
                folder.mkdir()
                (folder / filename).write_text("{}\n", encoding="utf-8")
            with mock.patch.object(eval_runtime, "DATASETS", root), \
                    mock.patch.object(eval_runtime, "ROOT", root):
                datasets = eval_runtime._datasets()
                defaults = eval_runtime._defaults([{"level": "T0"}], [], datasets)
        self.assertEqual([item["name"] for item in datasets], ["LOCAL-2026"])
        self.assertEqual(
            {item["name"]: item["file"] for item in datasets}["LOCAL-2026"],
            "LOCAL-2026/qa.jsonl",
        )
        self.assertEqual(defaults["dataset"], "LOCAL-2026")

    def test_scheduler_claim_and_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            scheduler = TriggerScheduler(default_registry(), ResultStore(Path(td) / "store.db"))
            self.assertTrue(scheduler.claim(
                "event-1", "T0", codes=("recall_in_domain",), extra={"formal": True},
            ))
            self.assertFalse(scheduler.claim(
                "event-1", "T0", codes=("recall_in_domain",), extra={"formal": True},
            ))
            at = datetime(2026, 12, 15, tzinfo=UTC)
            calls: list[tuple[str, ...]] = []
            self.assertIsNone(scheduler.tick(
                "not-due", at, at.replace(day=14), lambda codes: calls.append(codes),
                level="T0", codes=("recall_in_domain",),
            ))
            self.assertEqual(scheduler.tick(
                "daily", at, at, lambda codes: calls.append(codes) or "ok",
                interval_days=1, level="T0", codes=("recall_in_domain",),
            ), "ok")
            self.assertEqual(calls, [("recall_in_domain",)])
            self.assertIsNone(scheduler.tick(
                "daily", at, at, lambda codes: calls.append(codes) or "ok",
                interval_days=1, level="T0", codes=("recall_in_domain",),
            ))


    def test_gate_infers_tier_from_result_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ResultStore(Path(td) / "store.db")
            row = {
                "metric_id": "recall_in_domain", "metric_run_id": "recall_in_domain:QA-D1",
                "name": "同域召回", "unit": "ratio", "value": 0.8,
                "status": "green", "record_kind": "formal",
                "datasets": [{"dataset_id": "QA-D1", "version": "v1", "sampling_strategy": "all"}],
                "provenance": {"trigger_level": "T0", "material_origin": "registered_resources"},
                "evidence_refs": [], "scoring_evidence_refs": [],
            }
            run = RunResult(
                batch_id="b-t0",
                scope=ResultScope(task_id="t", adapter_id="a", tested_system="s", track="PUBLIC"),
                diagnostic_id=None, status="completed", capability=None, capability_error=None,
                results=(row,), evidence=(),
                started_at="2026-12-15T09:00:00+00:00",
                finished_at="2026-12-15T09:01:00+00:00",
            )
            store.save_run(run)
            gate, _ = build_gate(store, "b-t0")
            self.assertEqual(gate["trigger_level"], "T0")
            self.assertEqual(gate["status"], "inconclusive")
            self.assertNotIn("recall_in_domain", gate.get("missing_metric_ids", []))
            self.assertTrue(gate.get("missing_metric_ids"))


class _FakeProcess:
    def __init__(self) -> None:
        self.returncode = 0
        self._done = False

    def poll(self) -> int | None:
        return self.returncode if self._done else None

    def wait(self) -> int:
        self._done = True
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self._done = True


class TestRuntimeApi(unittest.TestCase):
    def _app(self) -> TestClient:
        app = FastAPI()
        app.include_router(eval_runtime.router)
        return TestClient(app)

    def test_options_and_start_use_trigger_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store_path = root / "store.db"
            live = root / "live.json"
            logs = root / "logs"
            spawned: list[list[str]] = []

            def fake_popen(command: list[str], **kwargs: object) -> _FakeProcess:
                spawned.append(command)
                return _FakeProcess()

            adapters = [{"name": "fg_whitebox", "label": "fg_whitebox",
                         "mode": "whitebox", "modes": ["whitebox"],
                         "tested_system": "fastgpt", "base_url": ""}]
            datasets = [{"name": "LOCAL-2026", "label": "LOCAL-2026",
                         "file": "eval/datasets/LOCAL-2026/qa.jsonl", "n_cases": 107}]
            with mock.patch.object(eval_runtime, "manager", new=eval_runtime.RuntimeManager()), \
                    mock.patch.object(eval_runtime, "_adapters", return_value=adapters), \
                    mock.patch.object(eval_runtime, "_datasets", return_value=datasets), \
                    mock.patch.object(eval_runtime, "LIVE", live), \
                    mock.patch.object(eval_runtime, "LOG_DIR", logs), \
                    mock.patch.object(eval_runtime.subprocess, "Popen", side_effect=fake_popen), \
                    mock.patch.dict(os.environ, {"OPENKB_EVAL_REPORT_STORE": str(store_path)}):
                client = self._app()
                options = client.get("/ui/api/run/options")
                self.assertEqual(options.status_code, 200)
                self.assertEqual(len(options.json()["tiers"]), 4)
                self.assertEqual(options.json()["defaults"]["tier"], "T0")
                self.assertEqual(options.json()["defaults"]["dataset"], "LOCAL-2026")
                response = client.post("/ui/api/run/start", json={
                    "tier": "T0", "adapter": "fg_whitebox",
                    "dataset": "LOCAL-2026", "formal": True, "limit": 3,
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(any("--trigger-level" in command and "T0" in command
                                    for command in spawned))
                self.assertTrue(any("--formal" in command for command in spawned))
                for _ in range(100):
                    status = client.get("/ui/api/run/status").json()
                    job = status.get("job") or {}
                    if not status.get("active") and job.get("status") in {"done", "failed", "stopped"}:
                        break
                    time.sleep(0.02)
                self.assertFalse(status.get("active"))
                self.assertEqual(job.get("status"), "done")
                trigger_status = None
                for _ in range(50):
                    with ResultStore(store_path).connect() as db:
                        row = db.execute("SELECT status FROM eval_triggers").fetchone()
                    trigger_status = row[0] if row else None
                    if trigger_status == "completed":
                        break
                    time.sleep(0.02)
                self.assertEqual(trigger_status, "completed")
                history = client.get("/ui/api/run/status").json()
                self.assertEqual(history["job"]["limit"], 3)


if __name__ == "__main__":
    unittest.main()
