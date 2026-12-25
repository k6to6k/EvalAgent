"""指标目标线执行器：真实读写共享库 ``metric_target`` 表，并可撤销。

权威文档 §3.4.8 的「阈值调整」变更对象，落到指标目标线（``metric_target.target_value``），
即「被测系统某指标考多少分算合格」那条线，而不是 Agent 自身的劣化触发阈值（后者是
REQ-F-07 设计红线「代理不得修改自身阈值」禁止的对象，载体为 ``rules YAML`` 的
``threshold``）。

执行器绑定一个共享库 SQLite 文件与一个被测系统标识（``system_code``，即
``EvolutionRuntime`` 里的 ``target_id``），实施时改该系统的指标目标线，撤销时恢复旧值。

``change_content`` 约定（扁平 dict，单指标）：
    before = {"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.5}
    after  = {"metric_code": "recall_multi_hop", "target_relation": "gte", "target_value": 0.6}

即：``metric_code`` 定位指标，``target_relation``（gte/lte/eq）与 ``target_value`` 为被改
字段；``after`` 可省略 ``target_relation``（沿用 before 的方向）。一次变更只作用于单指标。

状态模型：``metric_target`` 用 ``effective_from`` / ``effective_to`` 表达版本区间，
天然支持审计式变更（不物理删除历史）。``read_state`` 返回该系统全部目标线行（含历史
版本）的索引，键为 ``{metric_code}@{effective_from}``；``write_state`` 在同一事务内
先删除该系统全部行、再按状态写回。apply = 封口当前生效版本并新增版本，rollback =
删除新版本并复位旧版本，前后值均留痕（对齐 §3.4.9「记录操作人、时间与前后值」）。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from openkb_eval.evolve.change_executor import StatefulChangeExecutor
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationRequest, ProposalLifecycleError,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission

#: metric_target 表中可写字段（不含自增主键 id）。
_TARGET_COLUMNS = (
    "metric_code", "target_value", "target_relation",
    "tolerance_pp", "baseline_ref", "baseline_note",
    "effective_from", "effective_to",
)
_RELATIONS = ("gte", "lte", "eq")


class MetricTargetExecutor(StatefulChangeExecutor):
    """绑定共享库 ``metric_target`` 表，真实读写指标目标线并支持撤销。"""

    def __init__(
        self, db_path: str | Path, *, target_id: str, component: str = "target",
    ) -> None:
        self._db_path = Path(db_path)
        if not self._db_path.is_file():
            raise ValueError(f"共享库不存在: {self._db_path}")
        super().__init__(target_id=target_id, component=component, journal_path=self._db_path)

    # -- 连接与系统定位 ---------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self._db_path))
        db.row_factory = sqlite3.Row
        return db

    def _system_id(self) -> int:
        """把 ``target_id``（system_code）解析为 ``system.id``。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT id FROM system WHERE system_code = ?", (self.target_id,),
            ).fetchone()
        if row is None:
            raise ProposalLifecycleError(
                "SYSTEM_UNKNOWN", f"共享库找不到被测系统 {self.target_id}"
            )
        return int(row["id"])

    # -- 状态读写 ---------------------------------------------------------

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {key: row[key] for key in _TARGET_COLUMNS}

    @staticmethod
    def _key(metric_code: str, effective_from: str) -> str:
        return f"{metric_code}@{effective_from}"

    def read_state(self) -> dict[str, Any]:
        """返回该系统全部目标线行（含历史版本）的索引。"""
        system_id = self._system_id()
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM metric_target WHERE system_id = ? "
                "ORDER BY metric_code, effective_from",
                (system_id,),
            ).fetchall()
        return {
            self._key(row["metric_code"], row["effective_from"]): self._row_to_dict(row)
            for row in rows
        }

    def write_state(self, state: dict[str, Any]) -> None:
        """同一事务内全量对齐该系统的目标线行。"""
        system_id = self._system_id()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM metric_target WHERE system_id = ?", (system_id,))
            columns = ", ".join(_TARGET_COLUMNS)
            placeholders = ", ".join("?" for _ in _TARGET_COLUMNS)
            for row in state.values():
                db.execute(
                    f"INSERT INTO metric_target (system_id, {columns}) "
                    f"VALUES (?, {placeholders})",
                    (system_id, *(row[col] for col in _TARGET_COLUMNS)),
                )
            db.commit()

    # -- 变更校验 ---------------------------------------------------------

    @staticmethod
    def _locate(before: dict[str, Any], after: dict[str, Any]) -> str:
        """从 before/after 提取并校验 ``metric_code`` 一致性。"""
        before_code = before.get("metric_code")
        after_code = after.get("metric_code")
        if not before_code or not after_code or before_code != after_code:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", "目标线变更须指定同一 metric_code"
            )
        return str(before_code)

    def _current_active(self, state: dict[str, Any], metric_code: str) -> dict[str, Any]:
        """定位某指标当前生效（``effective_to IS NULL``）的目标线行，须唯一。"""
        active = [
            row for row in state.values()
            if row["metric_code"] == metric_code and row["effective_to"] is None
        ]
        if len(active) != 1:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", f"指标 {metric_code} 当前生效目标线不唯一或缺失"
            )
        return active[0]

    def validate_change(
        self, request: ImplementationRequest, source: ProposalSubmission,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        metric_code = self._locate(before, after)
        current = self.read_state()
        active = self._current_active(current, metric_code)

        # before 必须与当前生效目标线一致（漂移检测前置）。
        before_relation = before.get("target_relation")
        before_value = before.get("target_value")
        if (
            before_relation != active["target_relation"]
            or before_value is None
            or float(before_value) != float(active["target_value"])
        ):
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", "before 与当前生效目标线不符，疑似漂移"
            )

        # after 校验：方向沿用 before 时须显式可判，值须为有限数。
        relation = after.get("target_relation", before_relation)
        value = after.get("target_value")
        if relation not in _RELATIONS:
            raise ProposalLifecycleError(
                "CONFIG_CHANGE_INVALID", "目标线方向须为 gte/lte/eq 之一"
            )
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "目标线值须为数值")
        if relation == before_relation and float(value) == float(before_value):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "目标线未发生实际变化")

        now = utcnow().isoformat()
        after_state = dict(current)
        for key, row in current.items():
            if row["metric_code"] == metric_code and row["effective_to"] is None:
                after_state[key] = {**row, "effective_to": now}
        new_key = self._key(metric_code, now)
        after_state[new_key] = {
            "metric_code": metric_code,
            "target_value": float(value),
            "target_relation": relation,
            "tolerance_pp": active["tolerance_pp"],
            "baseline_ref": active["baseline_ref"],
            "baseline_note": active["baseline_note"],
            "effective_from": now,
            "effective_to": None,
        }
        return current, after_state

    def _validate_recorded_payload(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: Any, restore: dict[str, Any],
    ) -> None:
        """Check historical target-line declaration against actual before/after states.

        The append-only target row stores a generated effective_from timestamp,
        so the after digest is verified against current_version by the base
        method rather than recomputed.  Declared metric/direction/value must
        still match the original active row and the applied active row.
        """
        before = source.proposal.change_content.before
        after = source.proposal.change_content.after
        try:
            metric_code = self._locate(before, after)
            active_before = self._current_active(restore, metric_code)
            active_after = self._current_active(self.read_state(), metric_code)
        except ProposalLifecycleError as exc:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "原基线或当前目标线与提案指标不匹配",
            ) from exc
        relation_before = before.get("target_relation")
        value_before = before.get("target_value")
        relation_after = after.get("target_relation", relation_before)
        value_after = after.get("target_value")
        if (
            relation_before != active_before["target_relation"]
            or value_before is None
            or float(value_before) != float(active_before["target_value"])
            or relation_after not in _RELATIONS
            or not isinstance(value_after, (int, float)) or isinstance(value_after, bool)
            or relation_after != active_after["target_relation"]
            or float(value_after) != float(active_after["target_value"])
            or relation_after == relation_before and float(value_after) == float(value_before)
        ):
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_PAYLOAD_MISMATCH", "指标目标线原提案与历史回执实际前后状态不一致",
            )


__all__ = ["MetricTargetExecutor"]
