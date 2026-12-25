"""证据库写入：逐题结果、探针往返与报告证据链落库。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from openkb_eval.metrics.backend_results import result_record_kind
from openkb_eval.report.redaction import redact_evidence

DEFAULT_REPORT_STORE = "eval/report_store.db"


def default_report_store_path() -> str:
    """报告中心的默认运行档案路径；OPENKB_EVAL_REPORT_STORE 可覆盖。"""
    return os.environ.get("OPENKB_EVAL_REPORT_STORE") or DEFAULT_REPORT_STORE


class ResultStore:
    """独立SQLite运行档案，不占用数据库组的业务表；每批原子写入、批次ID不可改写。"""

    def __init__(self, path: str | Path, *, shared_db: str | None = None) -> None:
        self.path = Path(path)
        if shared_db and self.path.resolve() == Path(shared_db).resolve():
            raise ValueError("内部档案与 v1.3 共用库须使用不同文件")
        self.shared_db = shared_db
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='run_metric' AND type='table'"
            ).fetchone():
                raise ValueError("请将 v1.3 库传给 --shared，不能作为内部 --store")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS report_snapshots (
                    id TEXT PRIMARY KEY, created TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_batches (
                    batch_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_batch_runs (
                    batch_id TEXT PRIMARY KEY REFERENCES eval_batches(batch_id),
                    run_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS report_agent_inputs (
                    batch_id TEXT NOT NULL REFERENCES eval_batches(batch_id),
                    revision INTEGER NOT NULL, task_id TEXT NOT NULL,
                    imported_at TEXT NOT NULL, source TEXT NOT NULL,
                    digest TEXT NOT NULL, payload TEXT NOT NULL, submission TEXT NOT NULL,
                    PRIMARY KEY(batch_id, revision));
                CREATE TABLE IF NOT EXISTS report_agent_directory (
                    batch_id TEXT PRIMARY KEY REFERENCES eval_batches(batch_id),
                    digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_evidence (
                    evidence_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_tasks (
                    task_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_batch_reports (
                    report_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, batch_id TEXT NOT NULL,
                    metadata TEXT NOT NULL, content BLOB NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES eval_tasks(task_id),
                    FOREIGN KEY (batch_id) REFERENCES eval_batches(batch_id));
                CREATE TABLE IF NOT EXISTS eval_task_archives (
                    task_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS eval_task_archive_audit (
                    task_id TEXT PRIMARY KEY, operator TEXT NOT NULL, archived_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_task_deletions (task_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS eval_triggers (
                    event_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS report_export_jobs (
                    job_id TEXT PRIMARY KEY, owner TEXT, error TEXT, expires_at REAL);
                CREATE TABLE IF NOT EXISTS eval_exports (
                    job_id TEXT PRIMARY KEY, file_id TEXT UNIQUE NOT NULL,
                    filename TEXT NOT NULL, content BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS eval_requests (
                    request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT NOT NULL);
            """)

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
        refs = {e["evidence_id"] for e in payload["evidence"]}
        for result in payload["results"]:
            if (
                set(result.get("evidence_refs", []) + result.get("scoring_evidence_refs", []))
                - refs
            ):
                raise ValueError("结果引用了不存在的证据")
            # 保存执行记录不等于成为正式指标；不自动抬高样本或覆盖资格。
            result["record_kind"] = result_record_kind(result)
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self.connect() as db:
            existing = db.execute(
                "SELECT payload FROM eval_batches WHERE batch_id=?", (run.batch_id,)
            ).fetchone()
            if existing:
                if existing[0] != encoded:
                    raise ValueError("同批次ID禁止覆盖不同结果")
                return
            db.execute(
                "INSERT INTO eval_batches VALUES (?,?,?)",
                (run.batch_id, run.scope.task_id, encoded),
            )
            if payload.get("finished_at"):
                summary = {
                    "id": run.scope.task_id,
                    "batch_id": run.batch_id,
                    "display_code": run.scope.task_id,
                    "adapter_id": run.scope.adapter_id,
                    "tested_system": run.scope.tested_system,
                    "status": run.status,
                    "progress": 100,
                    "report_ids": [],
                    "created_at": payload["started_at"],
                    "started_at": payload["started_at"],
                    "finished_at": payload["finished_at"],
                    "trigger_source": "sdk",
                    "allowed_actions": [],
                }
                db.execute(
                    "INSERT OR IGNORE INTO eval_tasks VALUES (?,?)",
                    (
                        run.scope.task_id,
                        json.dumps(
                            {
                                "task": summary,
                                "metrics": payload["results"],
                                "logs": [],
                                "error": None,
                            }
                        ),
                    ),
                )
            for entry in payload["evidence"]:
                db.execute(
                    "INSERT INTO eval_evidence VALUES (?,?)",
                    (entry["evidence_id"], json.dumps(entry, ensure_ascii=False)),
                )

    def load_run(self, batch_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM eval_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def evidence(self, evidence_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM eval_evidence WHERE evidence_id=?", (evidence_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def runs(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                json.loads(row[0])
                for row in db.execute("SELECT payload FROM eval_batches ORDER BY rowid DESC")
            ]

    def bind_batch_runs(self, run_id: str, batch_ids: Iterable[str]) -> None:
        """把运行档案里的批次挂到 RUN 记录上；同一批次只属于一条 RUN。"""
        ids = [str(batch_id) for batch_id in batch_ids if batch_id]
        if not ids:
            return
        with self.connect() as db:
            missing = [
                batch_id for batch_id in ids
                if not db.execute(
                    "SELECT 1 FROM eval_batches WHERE batch_id=?", (batch_id,)
                ).fetchone()
            ]
            if missing:
                raise ValueError(f"RUN {run_id} 引用了未归档的批次：{', '.join(missing)}")
            db.executemany(
                "INSERT INTO eval_batch_runs(batch_id,run_id) VALUES (?,?) "
                "ON CONFLICT(batch_id) DO UPDATE SET run_id=excluded.run_id",
                [(batch_id, run_id) for batch_id in ids],
            )

    def batch_run_ids(self, batch_ids: Iterable[str] | None = None) -> dict[str, str]:
        """返回 batch_id → run_id；未登记的批次不返回，调用方负责显示未知。"""
        with self.connect() as db:
            if batch_ids is None:
                rows = db.execute("SELECT batch_id, run_id FROM eval_batch_runs").fetchall()
            else:
                ids = [str(batch_id) for batch_id in batch_ids if batch_id]
                if not ids:
                    return {}
                marks = ",".join("?" for _ in ids)
                rows = db.execute(
                    f"SELECT batch_id, run_id FROM eval_batch_runs WHERE batch_id IN ({marks})",
                    ids,
                ).fetchall()
        return {row[0]: row[1] for row in rows}

    def save_task(
        self,
        task_id: str,
        payload: dict[str, Any],
        *,
        report: tuple[dict[str, Any], bytes] | None = None,
    ) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self.connect() as db:
            db.execute(
                "INSERT INTO eval_tasks VALUES (?,?) ON CONFLICT(task_id) DO UPDATE SET payload=excluded.payload",
                (task_id, encoded),
            )
            if report is not None:
                metadata, content = report
                batch_id = metadata["batch_id"]
                linked = db.execute(
                    "SELECT 1 FROM eval_batches WHERE batch_id=? AND task_id=?", (batch_id, task_id)
                ).fetchone()
                if linked is None:
                    raise ValueError("报告关联的批次不属于该任务")
                db.execute(
                    "INSERT INTO eval_batch_reports VALUES (?,?,?,?,?)",
                    (
                        metadata["id"],
                        task_id,
                        batch_id,
                        json.dumps(metadata, ensure_ascii=False, allow_nan=False),
                        content,
                    ),
                )

    def report(self, report_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT metadata FROM eval_batch_reports WHERE report_id=?", (report_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def report_content(self, report_id: str) -> bytes | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT content FROM eval_batch_reports WHERE report_id=?", (report_id,)
            ).fetchone()
        return cast(bytes, row[0]) if row else None

    def task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT payload FROM eval_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def tasks(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                json.loads(row[0])
                for row in db.execute("SELECT payload FROM eval_tasks ORDER BY rowid DESC")
            ]

    def archive_task(self, task_id: str, operator: str, archived_at: str) -> dict[str, str]:
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO eval_task_archives VALUES (?)", (task_id,))
            db.execute(
                "INSERT OR IGNORE INTO eval_task_archive_audit VALUES (?,?,?)",
                (task_id, operator, archived_at),
            )
            row = db.execute(
                "SELECT operator, archived_at FROM eval_task_archive_audit WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return {"operator": row[0], "archived_at": row[1]}

    def archive_audit(self, task_id: str) -> dict[str, str] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT operator, archived_at FROM eval_task_archive_audit WHERE task_id=?",
                (task_id,),
            ).fetchone()
        return {"operator": row[0], "archived_at": row[1]} if row else None

    def mark_task_deleted(self, task_id: str) -> None:
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO eval_task_deletions VALUES (?)", (task_id,))

    def deleted_task_ids(self) -> set[str]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT task_id FROM eval_task_deletions")}

    def archived_task_ids(self) -> set[str]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT task_id FROM eval_task_archives")}

    def request(self, request_key: str) -> tuple[str, str] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT fingerprint,task_id FROM eval_requests WHERE request_key=?", (request_key,)
            ).fetchone()
            return cast(tuple[str, str] | None, row)

    def save_request(self, request_key: str, fingerprint: str, task_id: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO eval_requests VALUES (?,?,?)", (request_key, fingerprint, task_id)
            )

    def begin_export(self, job_id: str, owner: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO report_export_jobs(job_id,owner) VALUES (?,?)", (job_id, owner))

    def export_state(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT owner,error,expires_at FROM report_export_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return dict(zip(("owner", "error", "expires_at"), row, strict=True)) if row else None

    def fail_export(self, job_id: str | None = None) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE report_export_jobs SET error=? WHERE expires_at IS NULL "
                "AND error IS NULL AND (? IS NULL OR job_id=?)",
                ("EXPORT_INTERRUPTED" if job_id is None else "EXPORT_FAILED", job_id, job_id),
            )

    def save_export(self, job_id: str, file_id: str, filename: str, content: bytes) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO eval_exports VALUES (?,?,?,?)", (job_id, file_id, filename, content)
            )
            db.execute(
                "UPDATE report_export_jobs SET expires_at=? WHERE job_id=? AND error IS NULL",
                (time.time() + 300, job_id),
            )

    def export_file(
        self, *, job_id: str | None = None, file_id: str | None = None
    ) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT job_id,file_id,filename,content FROM eval_exports WHERE job_id=? OR file_id=?",
                (job_id, file_id),
            ).fetchone()
        return (
            dict(zip(("job_id", "file_id", "filename", "content"), row, strict=False))
            if row
            else None
        )

    def claim_trigger(self, event_id: str, snapshot: dict[str, Any]) -> bool:
        if not event_id.strip():
            raise ValueError("触发事件ID不能为空")
        encoded = json.dumps(snapshot, sort_keys=True)
        with self.connect() as db:
            row = db.execute(
                "SELECT snapshot FROM eval_triggers WHERE event_id=?", (event_id,)
            ).fetchone()
            if row:
                if row[0] != encoded:
                    raise ValueError("事件ID对应的注册表版本或执行清单已改变")
                return False
            db.execute("INSERT INTO eval_triggers VALUES (?,?,?)", (event_id, encoded, "running"))
        return True

    def finish_trigger(self, event_id: str, status: str) -> None:
        if status not in {"completed", "failed"}:
            raise ValueError("无效终态")
        with self.connect() as db:
            db.execute("UPDATE eval_triggers SET status=? WHERE event_id=?", (status, event_id))

    def export_run(self, batch_id: str) -> dict[str, Any]:
        payload = self.load_run(batch_id)
        if payload is None:
            raise KeyError(batch_id)
        return cast(dict[str, Any], redact_evidence(payload))


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return sha256(raw).hexdigest()
