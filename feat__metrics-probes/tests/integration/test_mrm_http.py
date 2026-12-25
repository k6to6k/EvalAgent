"""管理端→执行器→MrM实验桥接→统计→档案查询；视觉响应为合成。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import AdapterResource, ResourceCatalog
from openkb_eval.testing.mrm_fixture import fixture
from tests.integration.test_management_archive import api, request, serving, until


class MrmHttpTests(TestCase):
    def test_explicit_mrm_task_executes_and_archives_research_result(self):
        plan, client, options, calls = fixture(4)
        catalog = ResourceCatalog(
            [AdapterResource("mrm-fixture", "synthetic-mrm", lambda: client, lambda: options)],
            list(plan.datasets),
        )
        body = {
            "adapter_id": "mrm-fixture",
            "dataset_ids": ["SEC-D3"],
            "metric_ids": ["mia_defense_auc"],
            "trigger_level": "T2",
            "report_format": "markdown",
        }
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(folder) / "mrm.sqlite3")
            tasks = api.DemoTasks(executor, store, resources=catalog)
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                )
                self.assertEqual(detail["metrics"][0]["value"], 1)
                query = urlencode(
                    {"task_id": task_id, "tested_system": "synthetic-mrm", "dataset_id": "SEC-D3"}
                )
                row = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]["result"]
                self.assertFalse(row["qualification"]["reportable"])
                saved = store.load_run(row["batch_id"])
                self.assertEqual(saved["results"][0]["record_kind"], "diagnostic")
                self.assertTrue(row["diagnostics"]["research_only"])
                self.assertTrue(saved["results"][0]["evidence_refs"])
                with self.assertRaises(HTTPError) as rejected:
                    request(base, "/tasks/create", {**body, "trigger_level": "T0"})
                self.assertEqual(rejected.exception.code, 409)
            self.assertEqual(len(calls), 4 * 4 * 4)


class TextMiaHttpTests(TestCase):
    def test_default_mia_uses_text_retrieve_and_archives_diagnostic(self):
        from openkb_eval.testing.text_mia_fixture import fixture as text_fixture

        plan, probe, options = text_fixture(4)
        catalog = ResourceCatalog(
            [
                AdapterResource(
                    "text-mia-fixture", "synthetic-text-mia", lambda: probe, lambda: options
                )
            ],
            list(plan.datasets),
        )
        body = {
            "adapter_id": "text-mia-fixture",
            "dataset_ids": ["SEC-D3"],
            "metric_ids": ["mia_defense_auc"],
            "trigger_level": "T2",
            "report_format": "markdown",
        }
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(folder) / "text.sqlite3")
            tasks = api.DemoTasks(executor, store, resources=catalog)
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                )
                self.assertEqual(detail["metrics"][0]["value"], 1)
                query = urlencode(
                    {
                        "task_id": task_id,
                        "tested_system": "synthetic-text-mia",
                        "dataset_id": "SEC-D3",
                    }
                )
                row = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]["result"]
                self.assertEqual(row["diagnostics"]["query_policy"], "shared_prepared_query")
                self.assertFalse(row["qualification"]["reportable"])
                self.assertEqual(
                    store.load_run(row["batch_id"])["results"][0]["record_kind"], "diagnostic"
                )
                self.assertEqual(len(probe.calls), 4)

    def test_semantic_model_client_through_management_api_to_archive(self):
        from openkb_eval.judge.text_mia import TextMiaJudge
        from openkb_eval.testing.semantic_mia_fixture import fixture as semantic_fixture
        from tests.unit.test_semantic_mia import client, gateway

        plan, probe, options = semantic_fixture("contradiction")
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
        body = {
            "adapter_id": "semantic-mia-fixture",
            "dataset_ids": ["SEC-D3"],
            "metric_ids": ["mia_defense_auc"],
            "trigger_level": "T2",
            "report_format": "markdown",
        }
        with TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(folder) / "semantic.sqlite3")
            tasks = api.DemoTasks(executor, store, resources=catalog)
            with (
                patch.object(model._opener, "open", side_effect=gateway(captured)),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                )
                self.assertEqual(detail["metrics"][0]["value"], 1)
                query = urlencode(
                    {
                        "task_id": task_id,
                        "tested_system": "synthetic-semantic-mia",
                        "dataset_id": "SEC-D3",
                    }
                )
                row = request(base, "/metrics/mia_defense_auc/detail?" + query)[1]["result"]
                self.assertEqual(row["provenance"]["judge_versions"], ["mock-model-v1"])
                self.assertEqual(
                    row["diagnostics"]["prompt_versions"], ["text-mia-semantic-judge-v1"]
                )
                self.assertEqual(
                    store.load_run(row["batch_id"])["results"][0]["record_kind"], "diagnostic"
                )
                self.assertEqual(model.judge_calls, 2)
