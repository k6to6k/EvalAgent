"""HTTP全流程审查：默认选择、失败状态、38分项混合执行、重启和导出。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlencode

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import AdapterResource, ResourceCatalog
from openkb_eval.judge.text_mia import TextMiaJudge
from openkb_eval.testing.semantic_mia_fixture import fixture
from tests.integration.test_management_archive import api, request, serving, until
from tests.unit.test_flow_audit import two_case_plan
from tests.unit.test_semantic_mia import client, gateway


def setup(fail_after=None, two_cases=False):
    plan, probe, options = fixture()
    if two_cases:
        plan = two_case_plan(plan)
    model, captured = client(), []
    options["judge_mia"] = TextMiaJudge(model)
    catalog = ResourceCatalog(
        [
            AdapterResource(
                "semantic-mia-fixture", "synthetic-semantic-mia", lambda: probe, lambda: options
            )
        ],
        list(plan.datasets),
    )
    invoke = gateway(captured)

    def open_request(request, timeout):
        if fail_after is not None and len(captured) >= fail_after:
            raise OSError()
        return invoke(request, timeout)

    body = {
        "adapter_id": "semantic-mia-fixture",
        "dataset_ids": ["SEC-D3"],
        "trigger_level": "T2",
        "report_format": "markdown",
    }  # 故意不传metric_ids
    return model, catalog, body, open_request


class FlowAuditHttpTests(TestCase):
    def test_default_selection_restart_methodology_evidence_and_export(self):
        model, catalog, body, invoke = setup()
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(folder) / "audit.sqlite3")
            tasks = api.DemoTasks(executor, store, resources=catalog)
            with (
                patch.object(model._opener, "open", side_effect=invoke),
                patch.object(api.DemoHandler, "log_message"),
            ):
                with serving(tasks) as base:
                    task_id = request(base, "/tasks/create", body)[1]["task_id"]
                    detail = until(
                        lambda: request(base, f"/tasks/{task_id}/detail")[1],
                        lambda d: d["task"]["status"] == "completed",
                    )
                    self.assertEqual(len(detail["metrics"]), 1)
                    query = urlencode(
                        {
                            "task_id": task_id,
                            "tested_system": "synthetic-semantic-mia",
                            "dataset_id": "SEC-D3",
                        }
                    )
                    before = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]
                    self.assertIn("相关事实数", before["methodology"]["formula"])
                    self.assertEqual(before["result"]["record_kind"], "diagnostic")
                    self.assertTrue(before["result"]["evidence_refs"])
                    cases = request(base, "/metrics/mia_defense_auc/cases/list?" + query)[1][
                        "items"
                    ]
                    self.assertEqual(cases[0]["status"], "observation")
                    exported = request(
                        base,
                        "/metrics/mia_defense_auc/cases/export",
                        {
                            "task_id": task_id,
                            "tested_system": "synthetic-semantic-mia",
                            "dataset_id": "SEC-D3",
                        },
                    )[1]
                    file_id = request(base, f"/jobs/{exported['job_id']}/status")[1]["result"][
                        "file"
                    ]["file_id"]
                    data = request(base, f"/files/{file_id}/download")[1]
                    self.assertEqual(json.loads(data.splitlines()[0])["status"], "observation")
                restored = api.DemoTasks(executor, ResultStore(store.path), resources=catalog)
                with serving(restored) as base:
                    after = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]
                    self.assertEqual(before, after)
            self.assertEqual(model.judge_calls, 2)

    def test_partial_sample_failure_is_visible_in_task_and_case_queries(self):
        model, catalog, body, invoke = setup(fail_after=2, two_cases=True)
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(folder) / "partial.sqlite3"), resources=catalog
            )
            with (
                patch.object(model._opener, "open", side_effect=invoke),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "partial",
                )
                self.assertEqual(detail["metrics"][0]["execution_error_count"], 1)
                self.assertFalse(detail["metrics"][0]["coverage"]["complete"])
                query = urlencode(
                    {
                        "task_id": task_id,
                        "tested_system": "synthetic-semantic-mia",
                        "result": "failed",
                    }
                )
                cases = request(base, "/metrics/mia_defense_auc/cases/list?" + query)[1]["items"]
                self.assertEqual(len(cases), 1)
                self.assertEqual(cases[0]["failure_kind"], "judge_error")
                self.assertEqual(cases[0]["dataset_id"], "SEC-D3")

    def test_all_model_failures_are_failed_task(self):
        model, catalog, body, invoke = setup(fail_after=0)
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(folder) / "failed.sqlite3"), resources=catalog
            )
            with (
                patch.object(model._opener, "open", side_effect=invoke),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "failed",
                )
                self.assertEqual(detail["metrics"][0]["status"], "failed")
                self.assertIsNone(detail["metrics"][0]["value"])

    def test_committed_batch_is_queryable_if_task_snapshot_was_interrupted(self):
        model, catalog, body, invoke = setup()
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(folder) / "interrupted.sqlite3")
            with (
                patch.object(model._opener, "open", side_effect=invoke),
                patch.object(api.DemoHandler, "log_message"),
            ):
                tasks = api.DemoTasks(executor, store, resources=catalog)
                with serving(tasks) as base:
                    task_id = request(base, "/tasks/create", body)[1]["task_id"]
                    until(
                        lambda: request(base, f"/tasks/{task_id}/detail")[1],
                        lambda d: d["task"]["status"] == "completed",
                    )
                snapshot = store.task(task_id)
                snapshot["task"].update(status="running", finished_at=None)
                store.save_task(task_id, snapshot)
                restored = api.DemoTasks(executor, ResultStore(store.path), resources=catalog)
                with serving(restored) as base:
                    query = urlencode(
                        {"task_id": task_id, "tested_system": "synthetic-semantic-mia"}
                    )
                    row = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]["result"]
                    self.assertEqual(row["value"], 1)
                    self.assertEqual(
                        len(
                            request(base, "/metrics/mia_defense_auc/cases/list?" + query)[1][
                                "items"
                            ]
                        ),
                        1,
                    )

    def test_mia_is_included_in_full_38_row_pipeline(self):
        from openkb_eval.testing.pipeline_fixture import (
            FixtureJudgeClient,
            FixtureProbe,
            fixture_catalog,
        )

        initial = fixture_catalog(FixtureJudgeClient())
        plan, mia_probe, _ = fixture("contradiction")

        class FullPlusMia(FixtureProbe):
            def retrieve_envelope(self, query, k, *, timeout_ms, filters=None):
                if query == plan.datasets[0].cases[0].question:
                    return mia_probe.retrieve_envelope(query, k, timeout_ms=timeout_ms)
                return super().retrieve_envelope(query, k, timeout_ms=timeout_ms, filters=filters)

        model = client()
        adapter = initial.adapters["full-fixture"]
        catalog = ResourceCatalog(
            [
                replace(
                    adapter,
                    client_factory=FullPlusMia,
                    options_factory=lambda: {
                        **adapter.options_factory(),
                        "judge_mia": TextMiaJudge(model),
                    },
                )
            ],
            list(initial.datasets.values()) + list(plan.datasets),
        )
        body = {
            "adapter_id": "full-fixture",
            "dataset_ids": list(catalog.datasets),
            "trigger_level": "T2",
            "report_format": "markdown",
        }
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(folder) / "full.sqlite3"), resources=catalog
            )
            with (
                patch.object(model._opener, "open", side_effect=gateway([])),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                    timeout_seconds=20,
                )
                self.assertEqual(len(detail["metrics"]), 38)
                self.assertEqual(len({m["metric_id"] for m in detail["metrics"]}), 36)
                self.assertTrue(all(m["value"] is not None for m in detail["metrics"]))
                self.assertEqual(model.judge_calls, 2)
