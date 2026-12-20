"""从本机HTTP发起全类型合成评测，轮询、查明细、下载；可显式使用真实通用裁判API。"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Thread
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from demo_management_api import DemoServer, DemoTasks, DemoHandler
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.judge.config import client_from_environment
from openkb_eval.testing.pipeline_fixture import fixture_catalog, FixtureJudgeClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--judge', choices=('simulated', 'live'), required=True,
                        help='明确选择；live读取现有环境变量密钥，不回退模拟')
    parser.add_argument('--output', type=Path, help='报告新文件；包含实际结果及明细，不覆盖已有文件')
    parser.add_argument('--store', type=Path, help='持久结果及证据库，默认与output同名.sqlite3或runs/full_pipeline.sqlite3')
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error('输出文件已存在，请指定新路径')
    try:
        judge = client_from_environment() if args.judge == 'live' else FixtureJudgeClient()
    except ValueError as exc:
        parser.error(str(exc))
    catalog = fixture_catalog(judge)
    store_path = args.store or (args.output.with_suffix('.sqlite3') if args.output else Path('runs/full_pipeline.sqlite3'))
    with ThreadPoolExecutor(max_workers=1) as executor:
        tasks = DemoTasks(executor, ResultStore(store_path), resources=catalog)
        with DemoServer(0, tasks, None) as server:
            class QuietHandler(DemoHandler):
                def log_message(self, *args):
                    pass
            server.RequestHandlerClass = QuietHandler
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}/api/v1'
            def request(path, body=None):
                req = Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                              headers={'Content-Type': 'application/json'} if body is not None else {})
                with urlopen(req, timeout=300) as response:
                    raw = response.read()
                    return raw if response.headers.get_content_type() == 'application/x-ndjson' else json.loads(raw)
            try:
                accepted = request('/tasks/create', {'adapter_id': 'full-fixture',
                    'dataset_ids': list(catalog.datasets), 'trigger_level': 'T2', 'report_format': 'markdown'})
                task_id = accepted['task_id']
                deadline = time.monotonic() + 1500
                while True:
                    detail = request(f'/tasks/{task_id}/detail')
                    if detail['task']['status'] not in {'queued', 'running'}:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError('全链路演示超时')
                    time.sleep(0.5)
                query = urlencode({'tested_system': 'synthetic-full', 'task_id': task_id})
                metric = request('/metrics/extraction_hallucination/detail?' + query)
                cases = request('/metrics/stale_doc_rate/cases/list?' + query)
                job = request('/metrics/stale_doc_rate/cases/export', {'tested_system': 'synthetic-full', 'task_id': task_id})
                file = request(f"/jobs/{job['job_id']}/status")['result']['file']
                data = request(f"/files/{file['file_id']}/download")
                report = {'task_id': task_id, 'status': detail['task']['status'],
                          'judge_mode': args.judge, 'judge_requests': judge.judge_calls,
                          'real_model_requests': judge.judge_calls if args.judge == 'live' else 0,
                          'metric_runs': len(detail['metrics']), 'metrics': detail['metrics'],
                          'extraction_detail': metric, 'asset_cases': cases,
                          'downloaded_case_rows': len(data.splitlines()),
                          'archive_path': str(store_path.resolve()),
                          'tested_responses': 'synthetic',
                          'limitations': ['小样本观测', '安全审查及PII检测使用合成规则，不冒称接入专用模型', '不测试MIA或修改T0范围']}
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.open('x', encoding='utf-8') as output:
                        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
                print(json.dumps({k: v for k, v in report.items() if k not in {'metrics', 'extraction_detail', 'asset_cases'}},
                                 ensure_ascii=False, indent=2))
                if detail['task']['status'] != 'completed' or any(r['value'] is None for r in detail['metrics']):
                    raise SystemExit(1)
            finally:
                tasks.close()
                server.shutdown()
                thread.join(5)


if __name__ == '__main__':
    main()
