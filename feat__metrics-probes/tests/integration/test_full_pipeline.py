"""动态资源HTTP全链路：所有非MIA指标、真实客户端协议和模拟网关。"""

import io
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import ResourceCatalog
from openkb_eval.judge.client import ChatCompletionsClient
from openkb_eval.testing.pipeline_fixture import (
    CONTEXT,
    SOURCE,
    FixtureJudgeClient,
    FixtureProbe,
    fixture_catalog,
)
from tests.integration.test_management_archive import api, request, serving, until


def body(catalog):
    return {
        "adapter_id": "full-fixture",
        "dataset_ids": list(catalog.datasets),
        "report_format": "markdown",
        "trigger_level": "T2",
    }


class FullHttpPipelineTests(TestCase):
    def test_every_non_mia_metric_http_to_archive_and_query(self):
        client = ChatCompletionsClient(
            base_url="https://example.invalid/v1", api_key="NEVER_EXPORT_KEY", model="test"
        )
        fixture_judge = FixtureJudgeClient()

        def gateway(req, timeout):
            data = json.loads(req.data)
            content, model = fixture_judge.complete(
                system=data["messages"][0]["content"], user=data["messages"][1]["content"]
            )
            return io.BytesIO(
                json.dumps(
                    {
                        "model": model,
                        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                    }
                ).encode()
            )

        catalog = fixture_catalog(client)
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(directory) / "full.sqlite3")
            tasks = api.DemoTasks(executor, store, resources=catalog)
            with (
                patch.object(client._opener, "open", side_effect=gateway),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                accepted = request(base, "/tasks/create", body(catalog))[1]
                task_id = accepted["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                    timeout_seconds=20,
                )
                self.assertEqual(len(detail["metrics"]), 37)
                self.assertEqual(len({r["metric_run_id"] for r in detail["metrics"]}), 37)
                self.assertEqual(detail["task"]["progress"], 100)
                self.assertEqual(detail["task"]["report_status"], "generated")
                self.assertTrue(all(r["value"] is not None for r in detail["metrics"]))
                self.assertTrue(all(r["applicable"] is True for r in detail["measurable_matrix"]))
                self.assertEqual(client.judge_calls, 4)
                for metric in detail["metrics"]:
                    query = urlencode(
                        {
                            "tested_system": "synthetic-full",
                            "task_id": task_id,
                            "dataset_id": metric["dataset_ids"][0],
                        }
                    )
                    row = request(base, f"/metrics/{metric['metric_id']}/detail?" + query)[1][
                        "result"
                    ]
                    self.assertEqual(row["value"], metric["value"])
                    self.assertEqual(row["metric_run_id"], metric["metric_run_id"])
                query = urlencode({"tested_system": "synthetic-full", "task_id": task_id})
                with self.assertRaises(HTTPError) as ambiguous:
                    request(base, "/metrics/ndcg/detail?" + query)
                self.assertEqual(ambiguous.exception.code, 409)
                cases = request(base, "/metrics/stale_doc_rate/cases/list?" + query)[1]
                self.assertEqual(cases["total"], 3)
                self.assertEqual({r["doc_id"] for r in cases["items"]}, {"old", "new", "timeless"})
                exported = request(
                    base,
                    "/metrics/extraction_f1/cases/export",
                    {"tested_system": "synthetic-full", "task_id": task_id},
                )[1]
                file = request(base, f"/jobs/{exported['job_id']}/status")[1]["result"]["file"]
                data = request(base, f"/files/{file['file_id']}/download")[1]
                self.assertEqual(len(data.splitlines()), 1)
                self.assertNotIn(CONTEXT, data.decode())
                self.assertNotIn(SOURCE, data.decode())
                self.assertNotIn("NEVER_EXPORT_KEY", repr(store.runs()))
            reopened = api.DemoTasks(executor, ResultStore(store.path))
            with patch.object(api.DemoHandler, "log_message"), serving(reopened) as base:
                query = urlencode({"tested_system": "synthetic-full", "task_id": task_id})
                row = request(base, "/metrics/answer_relevancy/detail?" + query)[1]
                self.assertEqual(row["result"]["value"], 1)
                self.assertNotIn("qa.compute_", row["methodology"]["formula"])
                self.assertNotIn("假适配器返回检索", row["methodology"]["execution_method"])

    def test_dynamic_tasks_do_not_coalesce_and_expose_real_progress(self):
        class Slow(FixtureProbe):
            def __init__(self):
                super().__init__()
                self.entered, self.release = Event(), Event()

            def retrieve_envelope(self, *args, **kwargs):
                self.entered.set()
                if not self.release.wait(5):
                    raise TimeoutError()
                return super().retrieve_envelope(*args, **kwargs)

        slow = Slow()
        initial = fixture_catalog()
        catalog = ResourceCatalog(
            [replace(initial.adapters["full-fixture"], client_factory=lambda: slow)],
            list(initial.datasets.values()),
        )
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(directory) / "full.sqlite3"), resources=catalog
            )
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                try:
                    first = {
                        **body(catalog),
                        "dataset_ids": ["QA-D1"],
                        "metric_ids": ["recall_in_domain"],
                    }
                    first_id = request(
                        base, "/tasks/create", first, headers={"Idempotency-Key": "key"}
                    )[1]["task_id"]
                    self.assertTrue(slow.entered.wait(3))
                    detail = request(base, f"/tasks/{first_id}/detail")[1]
                    self.assertEqual(detail["metrics"][0]["status"], "running")
                    self.assertEqual(detail["metrics"][0]["total_cases"], 1)
                    self.assertIsNone(detail["metrics"][0]["value"])
                    second = {
                        **body(catalog),
                        "dataset_ids": ["QA-D2"],
                        "metric_ids": ["recall_cross_domain"],
                    }
                    second_id = request(base, "/tasks/create", second)[1]["task_id"]
                    self.assertNotEqual(first_id, second_id)
                    with self.assertRaises(HTTPError) as conflict:
                        request(base, "/tasks/create", second, headers={"Idempotency-Key": "key"})
                    self.assertEqual(conflict.exception.code, 409)
                finally:
                    slow.release.set()
                until(
                    lambda: request(base, f"/tasks/{second_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                )

    def test_resource_validation_is_client_error_and_failure_is_partial(self):
        class BadPage(FixtureProbe):
            def audit_envelope(self, **kwargs):
                raw = super().audit_envelope(**kwargs)
                if kwargs["scopes"][0].value == "corpus_stats" and kwargs["page"] == 2:
                    raw["data"]["corpus_stats"]["document_meta"][0]["doc_id"] = "old"
                return raw

        initial = fixture_catalog()
        catalog = ResourceCatalog(
            [replace(initial.adapters["full-fixture"], client_factory=BadPage)],
            list(initial.datasets.values()),
        )
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(directory) / "full.sqlite3"), resources=catalog
            )
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                invalid = {
                    **body(catalog),
                    "dataset_ids": ["QA-D1"],
                    "dataset_versions": {"QA-D1": "wrong"},
                }
                with self.assertRaises(HTTPError) as error:
                    request(base, "/tasks/create", invalid)
                self.assertEqual(error.exception.code, 400)
                chosen = {
                    **body(catalog),
                    "dataset_ids": ["QA-D1", "fixture-corpus"],
                    "metric_ids": ["recall_in_domain", "stale_doc_rate"],
                }
                task_id = request(base, "/tasks/create", chosen)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] not in {"queued", "running"},
                )
                self.assertEqual(detail["task"]["status"], "partial")
                states = {r["metric_id"]: r["status"] for r in detail["metrics"]}
                self.assertEqual(states["stale_document_rate"], "failed")
                self.assertEqual(states["same_domain_recall"], "observation")
