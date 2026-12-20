"""metric_drop Incident 的 SQLite 持久化存储与状态审计。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Callable

from openkb_eval.agent_core.models import Incident, IncidentStatus
from openkb_eval.evolve.incident_merge import (
    IncidentMergeConflict, IncidentResolution, _merge, _prepare_request,
    _validate_metric_draft,
)


@dataclass(frozen=True)
class IncidentStatusEvent:
    """一次已提交的状态变化；状态快照可变，历史事件只追加。"""

    from_status: IncidentStatus
    to_status: IncidentStatus
    actor: str
    reason: str | None
    changed_at: str


class SqliteIncidentStore:
    """使用文件数据库保存当前事件、业务键、Run 幂等记录和原始观察。

    ``BEGIN IMMEDIATE`` 串行化跨连接写入；同一实例的线程由锁保护。
    事件当前快照可以更新，逐 Run 观察只追加，便于回溯每次合并依据。
    """

    _DDL = """
    CREATE TABLE IF NOT EXISTS incident (
        incident_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS incident_key (
        business_key TEXT PRIMARY KEY,
        incident_id TEXT NOT NULL REFERENCES incident(incident_id)
    );
    CREATE TABLE IF NOT EXISTS incident_run (
        run_id TEXT PRIMARY KEY,
        keys_json TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        incident_id TEXT NOT NULL REFERENCES incident(incident_id)
    );
    CREATE TABLE IF NOT EXISTS incident_observation (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_id TEXT NOT NULL REFERENCES incident(incident_id),
        run_id TEXT NOT NULL UNIQUE REFERENCES incident_run(run_id),
        draft_payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS incident_status_event (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        incident_id TEXT NOT NULL REFERENCES incident(incident_id),
        from_status TEXT NOT NULL,
        to_status TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT,
        changed_at TEXT NOT NULL
    );
    """

    _TRANSITIONS = {
        IncidentStatus.OPEN: {IncidentStatus.ASSIGNED, IncidentStatus.IGNORED},
        IncidentStatus.ASSIGNED: {IncidentStatus.CLOSED},
    }

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        # SQLite 的内存/临时数据库在关闭后即消失，不能供真实运行持久化。
        self.durable = self.path not in {"", ":memory:"}
        self._lock = RLock()
        self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False,
                                     isolation_level=None)
        self._conn.execute("PRAGMA foreign_keys = ON")
        # executescript 会提交已有事务，因此仅在初始化时运行。
        self._conn.executescript(self._DDL)

    def resolve(
        self, draft: Incident, *, keys: tuple[str, ...], run_id: str,
        validate_resolved: Callable[[Incident], None] | None = None,
    ) -> IncidentResolution:
        """原子创建、合并或重放；校验失败时不占用任何键或 run_id。"""
        normalized, fingerprint = _prepare_request(draft, keys, run_id)
        keys_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                previous = self._conn.execute(
                    "SELECT keys_json, fingerprint, incident_id FROM incident_run WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if previous is not None:
                    if previous[:2] != (keys_json, fingerprint):
                        raise IncidentMergeConflict("同一 run_id 使用了不同的键或事件草案")
                    incident = self._read_incident(previous[2])
                    if validate_resolved is not None:
                        validate_resolved(incident)
                    self._conn.commit()
                    return IncidentResolution(incident, "replayed")

                owners = set()
                for key in normalized:
                    row = self._conn.execute(
                        "SELECT incident_id FROM incident_key WHERE business_key = ?", (key,)
                    ).fetchone()
                    if row is not None:
                        owners.add(row[0])
                if len(owners) > 1:
                    raise IncidentMergeConflict("本轮多个命中键分别指向不同历史事件")

                if owners:
                    owner = next(iter(owners))
                    incident = _merge(self._read_incident(owner), draft)
                    disposition = "merged"
                    _validate_metric_draft(incident)
                    if validate_resolved is not None:
                        # 回调在事务内检查合并窗口；失败会回滚键、快照和观察记录。
                        validate_resolved(incident)
                    self._conn.execute(
                        "UPDATE incident SET payload = ? WHERE incident_id = ?",
                        (incident.model_dump_json(), owner),
                    )
                else:
                    if self._conn.execute(
                        "SELECT 1 FROM incident WHERE incident_id = ?", (draft.incident_id,)
                    ).fetchone() is not None:
                        raise IncidentMergeConflict("incident_id 已被其他事件占用")
                    incident = draft.model_copy(deep=True)
                    disposition = "created"
                    if validate_resolved is not None:
                        validate_resolved(incident)
                    self._conn.execute(
                        "INSERT INTO incident (incident_id, payload) VALUES (?, ?)",
                        (incident.incident_id, incident.model_dump_json()),
                    )

                for key in normalized:
                    # 已有键仍属于同一事件；只为新命中键建立归属。
                    row = self._conn.execute(
                        "SELECT incident_id FROM incident_key WHERE business_key = ?", (key,)
                    ).fetchone()
                    if row is None:
                        self._conn.execute(
                            "INSERT INTO incident_key (business_key, incident_id) VALUES (?, ?)",
                            (key, incident.incident_id),
                        )
                self._conn.execute(
                    "INSERT INTO incident_run (run_id, keys_json, fingerprint, incident_id) "
                    "VALUES (?, ?, ?, ?)",
                    (run_id, keys_json, fingerprint, incident.incident_id),
                )
                self._conn.execute(
                    "INSERT INTO incident_observation (incident_id, run_id, draft_payload) "
                    "VALUES (?, ?, ?)",
                    (incident.incident_id, run_id, draft.model_dump_json()),
                )
                self._conn.commit()
                return IncidentResolution(incident.model_copy(deep=True), disposition)
            except Exception:
                self._conn.rollback()
                raise

    def _read_incident(self, incident_id: str) -> Incident:
        row = self._conn.execute(
            "SELECT payload FROM incident WHERE incident_id = ?", (incident_id,)
        ).fetchone()
        if row is None:
            raise IncidentMergeConflict(f"事件 {incident_id} 的键归属记录缺少事件快照")
        return Incident.model_validate_json(row[0])

    def get(self, incident_id: str) -> Incident | None:
        """读取当前事件快照；返回值不共享存储内部状态。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM incident WHERE incident_id = ?", (incident_id,)
            ).fetchone()
            return Incident.model_validate_json(row[0]) if row is not None else None

    def run_ids(self, incident_id: str) -> tuple[str, ...]:
        """按提交顺序读取观察运行，仅用于事件审计，不替代 AgentRunLog。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id FROM incident_observation WHERE incident_id = ? ORDER BY sequence",
                (incident_id,),
            ).fetchall()
            return tuple(row[0] for row in rows)

    def transition(
        self, incident_id: str, to_status: IncidentStatus, *,
        actor: str, reason: str | None = None,
    ) -> Incident:
        """原子更新状态并追加审计；终态释放活动键，历史 Run 不受影响。

        同状态重试返回当前快照，不产生重复审计事件。ignored 必须有理由。
        """
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("状态变更必须提供非空 actor")
        if not isinstance(to_status, IncidentStatus):
            raise ValueError("to_status 必须是 IncidentStatus")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("reason 必须是非空字符串或 None")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                incident = self._read_incident(incident_id)
                if incident.status is to_status:
                    self._conn.commit()
                    return incident
                if to_status is IncidentStatus.IGNORED and reason is None:
                    raise ValueError("忽略事件必须记录理由")
                if to_status not in self._TRANSITIONS.get(incident.status, set()):
                    raise IncidentMergeConflict(
                        f"事件状态不允许从 {incident.status.value} 变为 {to_status.value}")
                previous = incident.status
                incident.status = to_status
                changed_at = datetime.now(timezone.utc).isoformat()
                self._conn.execute("UPDATE incident SET payload = ? WHERE incident_id = ?",
                                   (incident.model_dump_json(), incident_id))
                self._conn.execute(
                    "INSERT INTO incident_status_event "
                    "(incident_id, from_status, to_status, actor, reason, changed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (incident_id, previous.value, to_status.value, actor, reason, changed_at),
                )
                if to_status in {IncidentStatus.IGNORED, IncidentStatus.CLOSED}:
                    # 键只索引活动事件；旧触发事实留在 incident_run/observation 中。
                    self._conn.execute("DELETE FROM incident_key WHERE incident_id = ?", (incident_id,))
                self._conn.commit()
                return incident.model_copy(deep=True)
            except Exception:
                self._conn.rollback()
                raise

    def status_history(self, incident_id: str) -> tuple[IncidentStatusEvent, ...]:
        """按提交顺序读取公开的状态审计记录。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT from_status, to_status, actor, reason, changed_at "
                "FROM incident_status_event WHERE incident_id = ? ORDER BY sequence",
                (incident_id,),
            ).fetchall()
            return tuple(IncidentStatusEvent(IncidentStatus(old), IncidentStatus(new),
                                             actor, reason, changed_at)
                         for old, new, actor, reason, changed_at in rows)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteIncidentStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = ["IncidentStatusEvent", "SqliteIncidentStore"]
