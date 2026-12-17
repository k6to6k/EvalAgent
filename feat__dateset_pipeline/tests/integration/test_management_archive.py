"""通过真实本机HTTP验证任务→计分→档案→重启查询→明细导出。无模型/公司连接。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import json
import io
from dataclasses import replace
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

TOOLS = Path(__file__).resolve().parents[2] / 'tools'
sys.path.insert(0, str(TOOLS))
import demo_management_api as api
from openkb_eval.engine.evidence import ResultStore


@contextmanager
def serving(tasks):
    with api.DemoServer(0, tasks, None) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/api/v1'
        finally:
            server.shutdown()
            worker.join(3)


def request(base, path, body=None, *, method=None, headers=None):
    encoded = json.dumps(body).encode() if body is not None else None
    req = Request(base + path, data=encoded, method=method,
                  headers={**({'Content-Type': 'application/json'} if encoded else {}), **(headers or {})})
    with urlopen(req, timeout=5) as response:
        raw = response.read()
        return response.status, raw if response.headers.get_content_type() == 'application/x-ndjson' else json.loads(raw)


def until(call, expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = call()
        if expected(value):
            return value
        time.sleep(0.01)
    raise AssertionError('任务未在限时内达到预期状态')


BODY = {'adapter_id': 'demo-adapter', 'dataset_ids': ['QA-D1'],
        'trigger_level': 'T0', 'report_format': 'markdown'}


class ManagementArchiveTests(TestCase):
    def test_http_mixed_87_cases_t0_zero_judge_and_t1_nine_gateway_calls(self):
        from run_mixed_eval_batch import build_mixed_fixture
        from demo_answer_judge import synthetic_only
        from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
        from openkb_eval.judge.client import ChatCompletionsClient
        plan, _, _, fixtures, _ = build_mixed_fixture()
        labels = {(f.case.question, f.answer): f.labels for f in fixtures}
        client = ChatCompletionsClient(base_url='https://example.invalid/v1', api_key='SYNTHETIC_KEY', model='test')
        requests = []
        def gateway(request, timeout):
            body = json.loads(request.data)
            sample = json.loads(body['messages'][1]['content'])
            requests.append(request)
            decisions = [{'id': i, 'label': label} for i, label in enumerate(labels[(sample['question'], sample['answer'])])]
            return io.BytesIO(json.dumps({'model': 'mock-gateway-v1', 'choices': [
                {'message': {'content': json.dumps(decisions)}, 'finish_reason': 'stop'}]}).encode())
        judge = AnswerCorrectnessJudge(client)
        def setup(task_id):
            plan, probe, *_ = build_mixed_fixture()
            return replace(plan, scope=replace(plan.scope, task_id=task_id)), probe, {
                'check_isolation': synthetic_only, 'judge_answer': judge}
        body = {**BODY, 'adapter_id': 'demo-judge-adapter',
                'dataset_ids': [d.dataset_id for d in plan.datasets]}
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(executor, ResultStore(Path(directory) / 'management.sqlite3'), setup)
            with patch.object(client._opener, 'open', side_effect=gateway), patch.object(api.DemoHandler, 'log_message'), serving(tasks) as base:
                task_id = request(base, '/tasks/create', body)[1]['task_id']
                until(lambda: request(base, f'/tasks/{task_id}/detail')[1], lambda d: d['task']['status'] == 'completed')
                self.assertEqual(client.judge_calls, 0)
                task_id = request(base, '/tasks/create', {**body, 'trigger_level': 'T1'})[1]['task_id']
                detail = until(lambda: request(base, f'/tasks/{task_id}/detail')[1], lambda d: d['task']['status'] == 'completed')
                self.assertEqual(client.judge_calls, 9)
                self.assertEqual(len(detail['metrics']), 8)
                query = urlencode({'tested_system': 'synthetic', 'task_id': task_id})
                metric = request(base, '/metrics/answer_correctness/detail?' + query)[1]
                self.assertIsNotNone(metric['result']['value'])
                self.assertIn('mock-gateway-v1', repr(metric['result']['provenance']))
                self.assertTrue(all(r.full_url.endswith('/chat/completions') for r in requests))

    def test_http_archive_restart_cases_export_and_no_synthetic_raw_text(self):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            path = Path(directory) / 'management.sqlite3'
            tasks = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, 'log_message'), serving(tasks) as base:
                status, accepted = request(base, '/tasks/create', BODY, headers={'Idempotency-Key': 'restart-key'})
                self.assertEqual(status, 202)
                task_id = accepted['task_id']
                until(lambda: request(base, f'/tasks/{task_id}/detail')[1],
                      lambda value: value['task']['status'] == 'completed')
                status, listing = request(base, '/tasks/list?view=history&limit=1')
                self.assertEqual(listing['items'][0]['id'], task_id)
                logs = request(base, f'/tasks/{task_id}/logs/list?warnings_only=true')[1]
                self.assertEqual(logs['items'], [])
            # 新建服务对象并启动第二个HTTP监听；不复用原来的内存任务。
            restored = api.DemoTasks(executor, ResultStore(path))
            with patch.object(api.DemoHandler, 'log_message'), serving(restored) as base:
                duplicate = request(base, '/tasks/create', BODY, headers={'Idempotency-Key': 'restart-key'})[1]
                self.assertEqual(duplicate['task_id'], task_id)
                with self.assertRaises(HTTPError) as conflict:
                    request(base, '/tasks/create', {**BODY, 'trigger_level': 'T1'}, headers={'Idempotency-Key': 'restart-key'})
                self.assertEqual(conflict.exception.code, 409)
                self.assertEqual(request(base, f'/tasks/{task_id}/detail')[1]['task']['status'], 'completed')
                params = {'tested_system': 'synthetic', 'task_id': task_id, 'granularity': 'week'}
                query = urlencode(params)
                detail = request(base, '/metrics/same_domain_recall/detail?' + query)[1]
                self.assertEqual(detail['result']['value'], 0.5)
                trend = request(base, '/metrics/same_domain_recall/trend?' + query)[1]
                self.assertEqual(trend['points'][0]['value'], 0.5)
                cases = request(base, '/metrics/same_domain_recall/cases/list?' + query)[1]
                self.assertEqual(cases['items'][0]['case_id'], 'demo-case')
                self.assertEqual(cases['items'][0]['value'], 0.5)
                code, job = request(base, '/metrics/same_domain_recall/cases/export', params)
                self.assertEqual(code, 202)
                completed = request(base, f"/jobs/{job['job_id']}/status")[1]
                file_id = completed['result']['file']['file_id']
                _, raw = request(base, f'/files/{file_id}/download')
                row = json.loads(raw.decode('utf-8'))
                self.assertEqual(row['case_id'], 'demo-case')
                self.assertNotIn('合成检索片段', raw.decode('utf-8'))
                self.assertNotIn('如何报销', raw.decode('utf-8'))
                with self.assertRaises(HTTPError) as error:
                    request(base, '/metrics/same_domain_recall/trend?tested_system=synthetic&granularity=bad')
                self.assertEqual(error.exception.code, 400)

    def test_pause_finishes_current_probe_then_stops_dispatch_until_resume(self):
        class SlowClient(api.DemoClient):
            def __init__(self):
                self.entered, self.release = Event(), Event()
                self.calls = []
            def retrieve_envelope(self, query, k, *, timeout_ms):
                self.calls.append(k)
                self.entered.set()
                if len(self.calls) == 1:
                    if not self.release.wait(5):
                        raise TimeoutError()
                return super().retrieve_envelope(query, k, timeout_ms=timeout_ms)
        client = SlowClient()
        with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            tasks = api.DemoTasks(executor, ResultStore(Path(directory) / 'management.sqlite3'))
            with patch.object(api, 'DemoClient', return_value=client), patch.object(api.DemoHandler, 'log_message'), serving(tasks) as base:
                try:
                    task_id = request(base, '/tasks/create', BODY)[1]['task_id']
                    self.assertTrue(client.entered.wait(3))
                    request(base, f'/tasks/{task_id}/pause', method='POST')
                    client.release.set()
                    until(lambda: request(base, f'/tasks/{task_id}/detail')[1],
                          lambda value: value['task']['status'] == 'paused')
                    self.assertEqual(client.calls, [5])
                    request(base, f'/tasks/{task_id}/start', method='POST')
                    until(lambda: request(base, f'/tasks/{task_id}/detail')[1],
                          lambda value: value['task']['status'] == 'completed')
                    self.assertEqual(client.calls, [5, 10])
                finally:
                    client.release.set()
                    tasks.close()
