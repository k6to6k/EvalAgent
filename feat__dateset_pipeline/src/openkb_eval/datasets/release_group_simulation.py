"""In-memory experiments for atomic multi-dataset registration and release labels."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.numbering_preview import SCHEMES, load_quota_counts


class ReleaseGroupSimulation:
    """Exercise ledger transactions in an isolated in-memory mock ledger."""

    def __init__(self, quotas: dict[str, Any], initial_batches: list[dict[str, Any]]) -> None:
        self.quotas = load_quota_counts(quotas)
        self.ledger = lg.Ledger(":memory:")
        try:
            for payload in initial_batches:
                self.ledger.submit(lg.load_batch(payload), quotas=self.quotas, mode="mock")
            self.ledger._connection.execute(
                "CREATE TABLE simulated_release_groups (release_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL)"
            )
        except BaseException:
            self.ledger.close()
            raise

    def close(self) -> None:
        self.ledger.close()

    def submit_group(self, payload: dict[str, Any]) -> dict[str, Any]:
        release_id = payload.get("release_id")
        version = payload.get("release_version")
        scheme = payload.get("numbering_scheme")
        rows = payload.get("batches")
        if not isinstance(release_id, str) or not release_id.strip():
            raise ValueError("release_id 须为非空字符串")
        if not isinstance(version, str) or lg.VERSION_PATTERN.fullmatch(version) is None:
            raise ValueError("release_version 须为 x.y.z")
        if scheme not in SCHEMES:
            raise ValueError("numbering_scheme 须显式声明")
        if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
            raise ValueError("batches 须为非空批次数组")
        records = [lg.load_batch(row) for row in rows]
        if any(record.state != "released" for record in records):
            raise lg.InvalidEntry("事务实验的子批次须为 mock released")
        if len({record.dataset for record in records}) != len(records):
            raise lg.InvalidEntry("本实验接口每个数据集接收一个完整冻结版本")
        if len({record.batch_id for record in records}) != len(records):
            raise lg.InvalidEntry("组内 batch_id 须唯一")
        records.sort(key=lambda record: str(record.dataset))
        members = [
            {
                "dataset": record.dataset,
                "batch_id": record.batch_id,
                "version": record.version,
                "batch_sha256": lg.compute_batch_sha256(record),
            }
            for record in records
        ]
        identity = {
            "release_id": release_id,
            "release_version": version,
            "numbering_scheme": scheme,
            "members": members,
        }
        fingerprint = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        # Reuse the real ledger's validation and one transaction for all component writes.
        for record in records:
            self.ledger._validate(record, self.quotas, "mock")
        with self.ledger._transaction() as connection:
            stored = connection.execute(
                "SELECT fingerprint, receipt FROM simulated_release_groups WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if stored is not None:
                if stored["fingerprint"] != fingerprint:
                    raise lg.LedgerConflict("release_id 已绑定其他发布标签或批次内容")
                receipt = json.loads(stored["receipt"])
                return {**receipt, "status": "duplicate"}
            results = []
            for record in records:
                result = self.ledger._submit(
                    connection,
                    record,
                    self.quotas,
                    lg.compute_intent_sha256(record),
                    lg.compute_batch_sha256(record),
                    "mock",
                )
                results.append(
                    {
                        "dataset": record.dataset,
                        "status": result.status,
                        "batch_sha256": result.batch_sha256,
                    }
                )
            receipt = {
                **identity,
                "group_sha256": fingerprint,
                "status": "applied",
                "components": results,
                "mode": "mock",
                "release_authorized": False,
                "formal_units_added": 0,
            }
            connection.execute(
                "INSERT INTO simulated_release_groups VALUES (?, ?, ?)",
                (release_id, fingerprint, json.dumps(receipt, sort_keys=True)),
            )
            return receipt


def simulate_release_group(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("mode", "mock") != "mock":
        raise ValueError("本实验入口的 mode 须为 mock")
    quotas = payload.get("quotas")
    initial = payload.get("initial_batches", [])
    proposals = payload.get("proposals")
    if (
        not isinstance(quotas, dict)
        or not isinstance(initial, list)
        or any(not isinstance(row, dict) for row in initial)
    ):
        raise ValueError("quotas 须为对象，initial_batches 须为批次数组")
    if (
        not isinstance(proposals, list)
        or not proposals
        or any(not isinstance(row, dict) for row in proposals)
    ):
        raise ValueError("proposals 须为非空发布组数组")
    experiment = ReleaseGroupSimulation(quotas, initial)
    try:
        outcomes: list[dict[str, Any]] = []
        for proposal in proposals:
            before = experiment.ledger.effective_counts()
            before_history = len(experiment.ledger.history())
            before_groups = int(
                experiment.ledger._connection.execute(
                    "SELECT COUNT(*) FROM simulated_release_groups"
                ).fetchone()[0]
            )
            try:
                receipt = experiment.submit_group(proposal)
            except (lg.LedgerError, TypeError, ValueError, sqlite3.Error) as error:
                receipt = {
                    "status": "rejected",
                    "error": str(error),
                    "error_type": type(error).__name__,
                }
            after = experiment.ledger.effective_counts()
            after_history = len(experiment.ledger.history())
            after_groups = int(
                experiment.ledger._connection.execute(
                    "SELECT COUNT(*) FROM simulated_release_groups"
                ).fetchone()[0]
            )
            if receipt["status"] == "rejected" and (
                before != after or before_history != after_history or before_groups != after_groups
            ):
                raise RuntimeError("事务回滚实验出现部分写入")
            outcomes.append(
                {
                    "receipt": receipt,
                    "before": before,
                    "after": after,
                    "before_batches": before_history,
                    "after_batches": after_history,
                    "before_groups": before_groups,
                    "after_groups": after_groups,
                }
            )
        return {
            "status": "rejected"
            if any(item["receipt"]["status"] == "rejected" for item in outcomes)
            else "passed",
            "outcomes": outcomes,
            "final_effective": experiment.ledger.effective_counts(),
            "mode": "mock",
            "storage": "in_memory",
            "release_authorized": False,
            "formal_units_added": 0,
        }
    finally:
        experiment.close()
