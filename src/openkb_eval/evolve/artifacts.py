"""本地运行产物留痕：按运行 + 轮次保存计划与归因，供审计回读。

不写入共享库（v1.2/v1.3 表结构保持不变），只在本地运行库追加
``agent_artifact`` 表。计划在每次校验后落一条（含校验失败的版本），
归因在阶段结束后落一条。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.models import AttributionOutput, EvalRecipe

_DDL = """
CREATE TABLE IF NOT EXISTS agent_artifact (
    sequence   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL,
    round      INTEGER NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('recipe','attribution')),
    status     TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (run_id, round, kind, status)
);
CREATE INDEX IF NOT EXISTS agent_artifact_run ON agent_artifact (run_id, round);
"""


class SqliteArtifactStore:
    """本地产物存储；写操作幂等（同运行 + 轮次 + 类型 + 状态只留一条）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.executescript(_DDL)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save_recipe(self, run_id: str, round_no: int, recipe: EvalRecipe, errors: tuple[str, ...]) -> None:
        status = "FAILED" if errors else "PASSED"
        payload: dict[str, Any] = recipe.model_dump(mode="json")
        if errors:
            payload["validation_errors"] = list(errors)
        self._put(run_id, round_no, "recipe", status, payload)

    def save_attribution(self, run_id: str, round_no: int, output: AttributionOutput | None) -> None:
        if output is None:
            return
        self._put(run_id, round_no, "attribution", output.attribution.status.value,
                  output.model_dump(mode="json"))

    def _put(self, run_id: str, round_no: int, kind: str, status: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO agent_artifact (run_id, round, kind, status, payload) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(run_id, round, kind, status) "
                "DO UPDATE SET payload = excluded.payload",
                (run_id, round_no, kind, status, body),
            )

    def recipes(self, run_id: str) -> list[dict[str, Any]]:
        return self._read(run_id, "recipe")

    def attributions(self, run_id: str) -> list[dict[str, Any]]:
        return self._read(run_id, "attribution")

    def _read(self, run_id: str, kind: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT round, status, payload FROM agent_artifact "
                "WHERE run_id = ? AND kind = ? ORDER BY round, sequence", (run_id, kind),
            ).fetchall()
        return [
            {"round": row[0], "status": row[1], "payload": json.loads(row[2])}
            for row in rows
        ]
