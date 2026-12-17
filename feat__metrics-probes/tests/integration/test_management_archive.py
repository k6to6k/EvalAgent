"""通过真实本机HTTP验证任务→计分→档案→重启查询→明细导出。无模型/公司连接。"""

import io
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

TOOLS = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(TOOLS))
import demo_management_api as api  # noqa: E402

from openkb_eval.engine.evidence import ResultStore  # noqa: E402


@contextmanager
def serving(tasks):
    with api.DemoServer(0, tasks, None) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api/v1"
        finally:
            server.shutdown()
            worker.join(3)


def request(base, path, body=None, *, method=None, headers=None):
    encoded = json.dumps(body).encode() if body is not None else None
    req = Request(
        base + path,
        data=encoded,
        method=method,
        headers={**({"Content-Type": "application/json"} if encoded else {}), **(headers or {})},
    )
    with urlopen(req, timeout=5) as response:
        raw = response.read()
        return (
            response.status,
            raw
            if response.headers.get_content_type()
            in {"application/x-ndjson", "text/markdown", "application/pdf"}
            else json.loads(raw),
        )


def until(call, expected, *, timeout_seconds=5):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        value = call()
        if expected(value):
            return value
        time.sleep(0.01)
    raise AssertionError(f"任务未在 {timeout_seconds} 秒内达到预期状态")


BODY = {
    "adapter_id": "demo-adapter",
    "dataset_ids": ["QA-D1"],
    "trigger_level": "T0",
    "report_format": "markdown",
}


class ManagementArchiveTests(TestCase):
    def test_http_mixed_87_cases_t0_zero_judge_and_t1_nine_gateway_calls(self):
        from demo_answer_judge import synthetic_only
        from run_mixed_eval_batch import build_mixed_fixture

        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
        from openkb_eval.judge.client import ChatCompletionsClient

        plan, _, _, fixtures, _ = build_mixed_fixture()
        labels = {(f.case.question, f.answer): f.labels for f in fixtures}
        client = ChatCompletionsClient(
            base_url="https://example.invalid/v1", api_key="SYNTHETIC_KEY", model="test"
        )
        requests = []

        def gateway(request, timeout):
            body = json.loads(request.data)
            sample = json.loads(body["messages"][1]["content"])
            requests.append(request)
            decisions = [
                {"id": i, "label": label}
                for i, label in enumerate(labels[(sample["question"], sample["answer"])])
            ]
            return io.BytesIO(
                json.dumps(
                    {
                        "model": "mock-gateway-v1",
                        "choices": [
                            {"message": {"content": json.dumps(decisions)}, "finish_reason": "stop"}
                        ],
                    }
                ).encode()
            )

        judge = AnswerCorrectnessJudge(client)

        def setup(task_id):
            plan, probe, *_ = build_mixed_fixture()
            return (
                replace(plan, scope=replace(plan.scope, task_id=task_id)),
                probe,
                {"check_isolation": synthetic_only, "judge_answer": judge},
            )

        body = {
            **BODY,
            "adapter_id": "demo-judge-adapter",
            "dataset_ids": [d.dataset_id for d in plan.datasets],
        }
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(
                executor, ResultStore(Path(directory) / "management.sqlite3"), setup
            )
            with (
                patch.object(client._opener, "open", side_effect=gateway),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", body)[1]["task_id"]
                until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                    timeout_seconds=20,
                )
                self.assertEqual(client.judge_calls, 0)
                task_id = request(base, "/tasks/create", {**body, "trigger_level": "T1"})[1][
                    "task_id"
                ]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda d: d["task"]["status"] == "completed",
                    timeout_seconds=20,
                )
                self.assertEqual(client.judge_calls, 9)
                self.assertEqual(len(detail["metrics"]), 8)
                query = urlencode({"tested_system": "synthetic", "task_id": task_id})
                metric = request(base, "/metrics/answer_correctness/detail?" + query)[1]
                self.assertIsNotNone(metric["result"]["value"])
                self.assertIn("mock-gateway-v1", repr(metric["result"]["provenance"]))
                self.assertTrue(all(r.full_url.endswith("/chat/completions") for r in requests))

    def test_http_archive_restart_cases_export_and_no_synthetic_raw_text(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "management.sqlite3"
            tasks = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                status, accepted = request(
                    base, "/tasks/create", BODY, headers={"Idempotency-Key": "restart-key"}
                )
                self.assertEqual(status, 202)
                task_id = accepted["task_id"]
                until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1],
                    lambda value: value["task"]["status"] == "completed",
                )
                status, listing = request(base, "/tasks/list?view=history&limit=1")
                self.assertEqual(listing["items"][0]["id"], task_id)
                logs = request(base, f"/tasks/{task_id}/logs/list?warnings_only=true")[1]
                self.assertEqual(logs["items"], [])
            # 新建服务对象并启动第二个HTTP监听；不复用原来的内存任务。
            restored = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, "log_message"), serving(restored) as base:
                duplicate = request(
                    base, "/tasks/create", BODY, headers={"Idempotency-Key": "restart-key"}
                )[1]
                self.assertEqual(duplicate["task_id"], task_id)
                self.assertEqual(duplicate["report_status"], "generated")
                (report_id,) = duplicate["report_ids"]
                report = request(base, f"/reports/{report_id}/detail")[1]
                self.assertEqual(report["batch_id"], duplicate["batch_id"])
                self.assertEqual(report["source_task_ids"], [task_id])
                report_bytes = request(
                    base, report["file"]["download_url"].removeprefix("/api/v1")
                )[1]
                self.assertIn(duplicate["batch_id"], report_bytes.decode("utf-8"))
                self.assertNotIn("如何报销", report_bytes.decode("utf-8"))
                with self.assertRaises(HTTPError) as conflict:
                    request(
                        base,
                        "/tasks/create",
                        {**BODY, "trigger_level": "T1"},
                        headers={"Idempotency-Key": "restart-key"},
                    )
                self.assertEqual(conflict.exception.code, 409)
                self.assertEqual(
                    request(base, f"/tasks/{task_id}/detail")[1]["task"]["status"], "completed"
                )
                params = {"tested_system": "synthetic", "task_id": task_id, "granularity": "week"}
                query = urlencode(params)
                detail = request(base, "/metrics/same_domain_recall/detail?" + query)[1]
                self.assertEqual(detail["result"]["value"], 0.5)
                trend = request(base, "/metrics/same_domain_recall/trend?" + query)[1]
                self.assertEqual(trend["points"][0]["value"], 0.5)
                cases = request(base, "/metrics/same_domain_recall/cases/list?" + query)[1]
                self.assertEqual(cases["items"][0]["case_id"], "demo-case")
                self.assertEqual(cases["items"][0]["value"], 0.5)
                code, job = request(base, "/metrics/same_domain_recall/cases/export", params)
                self.assertEqual(code, 202)
                completed = request(base, f"/jobs/{job['job_id']}/status")[1]
                file_id = completed["result"]["file"]["file_id"]
                _, raw = request(base, f"/files/{file_id}/download")
                row = json.loads(raw.decode("utf-8"))
                self.assertEqual(row["case_id"], "demo-case")
                self.assertNotIn("合成检索片段", raw.decode("utf-8"))
                self.assertNotIn("如何报销", raw.decode("utf-8"))
                with self.assertRaises(HTTPError) as error:
                    request(
                        base,
                        "/metrics/same_domain_recall/trend?tested_system=synthetic&granularity=bad",
                    )
                self.assertEqual(error.exception.code, 400)

    def test_pdf_report_persists_and_can_be_downloaded(self):
        pytest.importorskip("reportlab")
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "report.sqlite3"
            tasks = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                accepted = request(base, "/tasks/create", {**BODY, "report_format": "pdf"})[1]
                task_id = accepted["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1]["task"],
                    lambda task: task["status"] == "completed",
                )
                self.assertEqual(detail["report_status"], "generated")
                (report_id,) = detail["report_ids"]
                report = request(base, f"/reports/{report_id}/detail")[1]
                self.assertEqual(report["batch_id"], detail["batch_id"])
                self.assertEqual(report["source_task_ids"], [task_id])
            restored = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, "log_message"), serving(restored) as base:
                saved = request(base, f"/tasks/{task_id}/detail")[1]["task"]
                self.assertEqual(saved["report_ids"], [report_id])
                self.assertEqual(request(base, f"/reports/{report_id}/detail")[1], report)
                with urlopen(base + f"/files/{report_id}/download", timeout=5) as response:
                    self.assertEqual(response.headers.get_content_type(), "application/pdf")
                    self.assertIn(f"{report_id}.pdf", response.headers["Content-Disposition"])
                    self.assertTrue(response.read().startswith(b"%PDF-"))

    def test_report_persistence_failure_leaves_results_and_no_dangling_id(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(directory) / "report-failure.sqlite3")
            with store.connect() as db:
                db.execute("""
                    CREATE TRIGGER fail_report BEFORE INSERT ON eval_batch_reports
                    BEGIN SELECT RAISE(ABORT, 'test failure'); END
                """)
            tasks = api.DemoTasks(executor, store)
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                task_id = request(base, "/tasks/create", BODY)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1]["task"],
                    lambda task: task["status"] == "completed",
                )
                self.assertEqual(detail["report_status"], "failed")
                self.assertEqual(detail["report_ids"], [])
                self.assertTrue(detail["report_reason"])
                self.assertIsNotNone(store.load_run(detail["batch_id"]))
                self.assertEqual(store.task(task_id)["task"]["report_ids"], [])
                with self.assertRaises(HTTPError) as missing:
                    request(base, f"/reports/report_{detail['batch_id']}/detail")
                self.assertEqual(missing.exception.code, 404)

    def test_missing_pdf_dependency_does_not_fail_the_evaluation(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            store = ResultStore(Path(directory) / "missing-pdf.sqlite3")
            tasks = api.DemoTasks(executor, store)
            with (
                patch.object(api, "render_pdf", side_effect=ImportError),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                task_id = request(base, "/tasks/create", {**BODY, "report_format": "pdf"})[1][
                    "task_id"
                ]
                detail = until(
                    lambda: request(base, f"/tasks/{task_id}/detail")[1]["task"],
                    lambda task: task["status"] == "completed",
                )
                self.assertEqual(detail["report_status"], "failed")
                self.assertEqual(detail["report_ids"], [])
                self.assertIn("openkb-eval[pdf]", detail["report_reason"])

    def test_e06_removes_finished_task_from_lists_but_preserves_archive(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "management.sqlite3"
            store = ResultStore(path)
            tasks = api.DemoTasks(executor, store, operator="local-qa")
            with patch.object(api.DemoHandler, "log_message"), serving(tasks) as base:
                key = {"Idempotency-Key": "e06-retry"}
                task_id = request(base, "/tasks/create", BODY, headers=key)[1]["task_id"]
                detail_path = f"/tasks/{task_id}/detail"
                detail = until(
                    lambda: request(base, detail_path)[1],
                    lambda value: value["task"]["status"] == "completed",
                )
                delete_path = f"/tasks/{task_id}/delete"
                items = request(base, "/tasks/list?view=history")[1]["items"]
                self.assertEqual(items[0]["allowed_actions"], ["archive"])
                with self.assertRaises(HTTPError) as wrong_method:
                    request(base, delete_path)
                self.assertEqual(wrong_method.exception.code, 405)
                with self.assertRaises(HTTPError) as body_not_allowed:
                    request(base, delete_path, {}, method="DELETE")
                self.assertEqual(body_not_allowed.exception.code, 400)
                with self.assertRaises(HTTPError) as conflict:
                    request(base, delete_path, method="DELETE")
                self.assertEqual(conflict.exception.code, 409)
                self.assertIn(
                    "已完成批次不可删除", json.loads(conflict.exception.read())["error"]["message"]
                )
                archive_path = f"/tasks/{task_id}/archive"
                expected = request(base, archive_path, method="POST")
                self.assertTrue(expected[1]["archived"])
                self.assertEqual(expected[1]["operator"], "local-qa")
                self.assertTrue(expected[1]["archived_at"])
                self.assertNotIn("deleted", expected[1])
                self.assertEqual(request(base, archive_path, method="POST"), expected)
                self.assertFalse(request(base, "/tasks/list")[1]["items"])
                self.assertTrue(
                    request(base, "/tasks/list?view=history")[1]["items"][0]["archived"]
                )
                self.assertEqual(
                    request(base, detail_path)[1]["task"]["report_ids"],
                    detail["task"]["report_ids"],
                )
                self.assertEqual(
                    request(base, "/tasks/create", BODY, headers=key)[1]["task_id"], task_id
                )
                with self.assertRaises(HTTPError) as missing_task:
                    request(base, "/tasks/missing/delete", method="DELETE")
                self.assertEqual(missing_task.exception.code, 404)

            restored = api.DemoTasks(executor, ResultStore(path), operator="local-qa")
            with patch.object(api.DemoHandler, "log_message"), serving(restored) as base:
                self.assertFalse(request(base, "/tasks/list")[1]["items"])
                self.assertEqual(request(base, archive_path, method="POST"), expected)
                restored_detail = request(base, detail_path)[1]
                self.assertTrue(restored_detail["task"]["archived"])
                self.assertEqual(
                    restored_detail["task"]["report_ids"], detail["task"]["report_ids"]
                )
                with self.assertRaises(HTTPError) as conflict:
                    request(base, delete_path, method="DELETE")
                self.assertEqual(conflict.exception.code, 409)
                batch = store.runs()[0]
                self.assertEqual(batch["scope"]["task_id"], task_id)
                query = urlencode({"tested_system": "synthetic", "task_id": task_id})
                metric = request(base, "/metrics/same_domain_recall/detail?" + query)[1]
                self.assertEqual(metric["result"]["value"], 0.5)
                refs = [ref for row in batch["results"] for ref in row["evidence_refs"]]
                self.assertTrue(refs)
                self.assertTrue(all(store.evidence(ref) is not None for ref in refs))

    def test_delete_queued_or_failed_keeps_reason_and_prevents_dispatch(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / "deleted.sqlite3"
            tasks = api.DemoTasks(executor, ResultStore(path))
            with (
                patch.object(executor, "submit") as submit,
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                queued = request(base, "/tasks/create", BODY)[1]["task_id"]
                self.assertEqual(request(base, f"/tasks/{queued}/delete", method="DELETE")[0], 200)
                worker, task = submit.call_args.args
                with patch.object(task.probe_client, "retrieve_envelope") as probe:
                    worker(task)
                    probe.assert_not_called()
                self.assertFalse(request(base, "/tasks/list")[1]["items"])
                self.assertEqual(
                    request(base, f"/tasks/{queued}/detail")[1]["error"]["code"], "TASK_DELETED"
                )

            reopened = ResultStore(path)
            restored = api.DemoTasks(executor, reopened)
            with (
                patch.object(api, "run_batch", side_effect=ValueError),
                patch.object(api.DemoHandler, "log_message"),
                serving(restored) as base,
            ):
                failed = request(base, "/tasks/create", BODY)[1]["task_id"]
                detail = until(
                    lambda: request(base, f"/tasks/{failed}/detail")[1],
                    lambda value: value["task"]["status"] == "failed",
                )
                self.assertEqual(request(base, f"/tasks/{failed}/delete", method="DELETE")[0], 200)
                self.assertFalse(request(base, "/tasks/list?view=history")[1]["items"])
                self.assertEqual(
                    request(base, f"/tasks/{failed}/detail")[1]["error"], detail["error"]
                )

    def test_pause_finishes_current_probe_then_stops_dispatch_until_resume(self):
        class SlowClient(api.DemoClient):
            def __init__(self):
                self.entered, self.release = Event(), Event()
                self.calls = []

            def retrieve_envelope(self, query, k, *, timeout_ms):
                self.calls.append(k)
                self.entered.set()
                if len(self.calls) == 1 and not self.release.wait(5):
                    raise TimeoutError()
                return super().retrieve_envelope(query, k, timeout_ms=timeout_ms)

        client = SlowClient()
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(executor, ResultStore(Path(directory) / "management.sqlite3"))
            with (
                patch.object(api, "DemoClient", return_value=client),
                patch.object(api.DemoHandler, "log_message"),
                serving(tasks) as base,
            ):
                try:
                    task_id = request(base, "/tasks/create", BODY)[1]["task_id"]
                    self.assertTrue(client.entered.wait(3))
                    with self.assertRaises(HTTPError) as active_task:
                        request(base, f"/tasks/{task_id}/delete", method="DELETE")
                    self.assertEqual(active_task.exception.code, 409)
                    request(base, f"/tasks/{task_id}/pause", method="POST")
                    client.release.set()
                    until(
                        lambda: request(base, f"/tasks/{task_id}/detail")[1],
                        lambda value: value["task"]["status"] == "paused",
                    )
                    self.assertEqual(client.calls, [5])
                    request(base, f"/tasks/{task_id}/start", method="POST")
                    until(
                        lambda: request(base, f"/tasks/{task_id}/detail")[1],
                        lambda value: value["task"]["status"] == "completed",
                    )
                    self.assertEqual(client.calls, [5, 10])
                finally:
                    client.release.set()
                    tasks.close()
