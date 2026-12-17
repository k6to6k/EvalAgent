"""证据库写入：逐题结果、探针往返与报告证据链落库。"""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Any
from contextlib import contextmanager
from collections.abc import Iterator

from openkb_eval.report.redaction import redact_evidence
from openkb_eval.metrics.backend_results import result_record_kind


class ResultStore:
    """独立SQLite运行档案，不占用数据库组的业务表；每批原子写入、批次ID不可改写。"""
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS eval_batches (
                    batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_evidence (
                    evidence_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_tasks (
                    task_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_triggers (
                    event_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_exports (
                    job_id TEXT PRIMARY KEY, file_id TEXT UNIQUE NOT NULL,
                    filename TEXT NOT NULL, content BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_requests (
                    request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL);
            ''')

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def save_run(self, run: Any) -> None:
        payload = asdict(run)
        refs = {e['evidence_id'] for e in payload['evidence']}
        for result in payload['results']:
            if set(result.get('evidence_refs', []) + result.get('scoring_evidence_refs', [])) - refs:
                raise ValueError('结果引用了不存在的证据')
            # 保存执行记录不等于成为正式指标；不自动抬高样本或覆盖资格。
            result['record_kind'] = result_record_kind(result)
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self.connect() as db:
            existing = db.execute('SELECT payload FROM eval_batches WHERE batch_id=?',
                                  (run.batch_id,)).fetchone()
            if existing:
                if existing[0] != encoded:
                    raise ValueError('同批次ID禁止覆盖不同结果')
                return
            db.execute('INSERT INTO eval_batches VALUES (?,?,?)',
                       (run.batch_id, run.scope.task_id, encoded))
            if payload.get('finished_at'):
                summary = {
                    'id': run.scope.task_id, 'display_code': run.scope.task_id,
                    'adapter_id': run.scope.adapter_id, 'tested_system': run.scope.tested_system,
                    'status': run.status, 'progress': 100, 'report_ids': [],
                    'created_at': payload['started_at'], 'started_at': payload['started_at'],
                    'finished_at': payload['finished_at'], 'trigger_source': 'sdk',
                    'allowed_actions': [],
                }
                db.execute('INSERT OR IGNORE INTO eval_tasks VALUES (?,?)',
                           (run.scope.task_id, json.dumps({'task': summary, 'metrics': payload['results'],
                                                         'logs': [], 'error': None})))
            for entry in payload['evidence']:
                db.execute('INSERT INTO eval_evidence VALUES (?,?)',
                           (entry['evidence_id'], json.dumps(entry, ensure_ascii=False)))

    def load_run(self, batch_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute('SELECT payload FROM eval_batches WHERE batch_id=?', (batch_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def evidence(self, evidence_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute('SELECT payload FROM eval_evidence WHERE evidence_id=?', (evidence_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def runs(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM eval_batches ORDER BY rowid DESC')]

    def save_task(self, task_id: str, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self.connect() as db:
            db.execute('INSERT INTO eval_tasks VALUES (?,?) ON CONFLICT(task_id) DO UPDATE SET payload=excluded.payload',
                       (task_id, encoded))

    def task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute('SELECT payload FROM eval_tasks WHERE task_id=?', (task_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def tasks(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT payload FROM eval_tasks ORDER BY rowid DESC')]

    def request(self, request_key: str) -> tuple[str, str] | None:
        with self.connect() as db:
            return db.execute('SELECT fingerprint,task_id FROM eval_requests WHERE request_key=?', (request_key,)).fetchone()

    def save_request(self, request_key: str, fingerprint: str, task_id: str) -> None:
        with self.connect() as db:
            db.execute('INSERT INTO eval_requests VALUES (?,?,?)', (request_key, fingerprint, task_id))

    def save_export(self, job_id: str, file_id: str, filename: str, content: bytes) -> None:
        with self.connect() as db:
            db.execute('INSERT INTO eval_exports VALUES (?,?,?,?)', (job_id, file_id, filename, content))

    def export_file(self, *, job_id: str | None = None, file_id: str | None = None) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute('SELECT job_id,file_id,filename,content FROM eval_exports WHERE job_id=? OR file_id=?',
                             (job_id, file_id)).fetchone()
        return dict(zip(('job_id', 'file_id', 'filename', 'content'), row)) if row else None

    def claim_trigger(self, event_id: str, snapshot: dict[str, Any]) -> bool:
        if not event_id.strip():
            raise ValueError('触发事件ID不能为空')
        encoded = json.dumps(snapshot, sort_keys=True)
        with self.connect() as db:
            row = db.execute('SELECT snapshot FROM eval_triggers WHERE event_id=?', (event_id,)).fetchone()
            if row:
                if row[0] != encoded:
                    raise ValueError('事件ID对应的注册表版本或执行清单已改变')
                return False
            db.execute('INSERT INTO eval_triggers VALUES (?,?,?)', (event_id, encoded, 'running'))
        return True

    def finish_trigger(self, event_id: str, status: str) -> None:
        if status not in {'completed', 'failed'}:
            raise ValueError('无效终态')
        with self.connect() as db:
            db.execute('UPDATE eval_triggers SET status=? WHERE event_id=?', (status, event_id))

    def export_run(self, batch_id: str) -> dict[str, Any]:
        payload = self.load_run(batch_id)
        if payload is None:
            raise KeyError(batch_id)
        return redact_evidence(payload)


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')
    return sha256(raw).hexdigest()
