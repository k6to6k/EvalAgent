"""运行记录持久化边界。

依据：
- v3.0 §8.3「以下均为逻辑数据结构，不强制要求物理表必须部署在 Agent 数据库中」；
- v3.0 §7.7「``AgentRunLog`` 追加记录、查询历史；所有运行均留痕；纠错通过新记录完成」。

本轮只定义**存储协议**与两个实现（内存 / SQLite 单表），不建完整数据库、不写迁移。
后续接入正式结果库时，实现同一个 ``RunLogStore`` 协议即可替换，不改五阶段代码。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from threading import RLock
from typing import Protocol

from openkb_eval.agent_core.models import AgentRunLog


class DuplicateRunLogError(ValueError):
    """同一 run_id 的运行记录已存在。"""


class RunLogStore(Protocol):
    """运行记录存储。所有实现都必须支持「按 run_id 取回」与「追加式保存」。"""

    def save(self, log: AgentRunLog) -> None:
        """保存一条运行记录。同一 run_id 重复保存视为错误，不覆盖历史事实。"""
        ...

    def get(self, run_id: str) -> AgentRunLog | None:
        """按 run_id 取回运行记录；不存在返回 None。"""
        ...

    def list_run_ids(self) -> list[str]:
        """按保存顺序返回全部 run_id，供审计与调试。"""
        ...


class InMemoryRunLogStore:
    """内存实现。框架期默认，保证 Mock 演示不写任何持久化位置。"""

    def __init__(self) -> None:
        self._logs: dict[str, AgentRunLog] = {}

    def save(self, log: AgentRunLog) -> None:
        if log.run_id in self._logs:
            raise DuplicateRunLogError(f"run_id 已存在，禁止覆盖历史运行记录: {log.run_id}")
        self._logs[log.run_id] = log.model_copy(deep=True)

    def get(self, run_id: str) -> AgentRunLog | None:
        log = self._logs.get(run_id)
        return log.model_copy(deep=True) if log is not None else None

    def list_run_ids(self) -> list[str]:
        return list(self._logs)

    def __len__(self) -> int:
        return len(self._logs)


class SqliteRunLogStore:
    """SQLite 实现：单表 ``agent_run_log``，整条记录以 JSON 存放。

    刻意**不**拆成 25 张业务表：本轮不创建完整数据库结构与迁移工程（用户要求），
    只提供「换存储不改流程」的接入点。表结构若后续由数据库设计文档确定，替换本类即可。
    """

    _DDL = """
    CREATE TABLE IF NOT EXISTS agent_run_log (
        run_id          TEXT PRIMARY KEY,
        terminal_state  TEXT NOT NULL,
        payload         TEXT NOT NULL,
        created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    );
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._lock = RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        try:
            with self._conn:
                self._conn.execute(self._DDL)
        except sqlite3.Error:
            self._conn.close()
            raise

    def save(self, log: AgentRunLog) -> None:
        payload = log.model_dump_json()
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO agent_run_log (run_id, terminal_state, payload) VALUES (?, ?, ?)",
                    (log.run_id, log.terminal_state.value, payload),
                )
        except sqlite3.IntegrityError as exc:
            if getattr(exc, "sqlite_errorname", None) in ("SQLITE_CONSTRAINT_PRIMARYKEY", "SQLITE_CONSTRAINT_UNIQUE"):
                raise DuplicateRunLogError(f"run_id 已存在，禁止覆盖历史运行记录: {log.run_id}") from exc
            raise

    def get(self, run_id: str) -> AgentRunLog | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM agent_run_log WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        return AgentRunLog.model_validate(json.loads(row[0]))

    def list_run_ids(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id FROM agent_run_log ORDER BY created_at, rowid"
            ).fetchall()
        return [row[0] for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteRunLogStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = ["DuplicateRunLogError", "InMemoryRunLogStore", "RunLogStore", "SqliteRunLogStore"]
