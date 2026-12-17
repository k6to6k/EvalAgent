"""Read-only batch identity, unit ID and version checks using the ledger's rules."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from openkb_eval.datasets import ledger as lg


@dataclass
class ConflictReport:
    status: str
    classification: str
    batch_id: str | None = None
    batch_sha256: str | None = None
    ledger_mode: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    units: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "classification": self.classification,
            "batch_id": self.batch_id,
            "batch_sha256": self.batch_sha256,
            "ledger_mode": self.ledger_mode,
            "checks": self.checks,
            "units": self.units,
            "read_only": True,
            "release_authorized": False,
            "scope": ["batch_structure", "batch_identity", "unit_ids", "version_change_rules"],
        }


@contextmanager
def _ledger_snapshot(path: Path) -> Iterator[lg.Ledger]:
    """Read a consistent SQLite backup and run existing rules against its in-memory copy."""
    if not path.is_file():
        raise lg.LedgerError(f"台账不存在：{path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as source, lg.Ledger(":memory:") as snapshot:
        source.execute("PRAGMA query_only = ON")
        row = source.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None or str(row[0]) != str(lg.SCHEMA_VERSION):
            raise lg.LedgerError(f"不支持的台账 schema_version：{None if row is None else row[0]}")
        # The public Ledger constructor initializes only this independent memory database.
        source.backup(snapshot._connection)
        yield snapshot


def check_batch(
    payload: dict[str, Any], *, ledger_path: str | Path | None = None
) -> ConflictReport:
    """Check IDs and version changes without evaluating review approval or quota capacity."""
    report = ConflictReport("failed", "conflict")
    raw_units = payload.get("units")
    if isinstance(raw_units, list):
        counts = Counter(
            item["unit_id"]
            for item in raw_units
            if isinstance(item, dict) and isinstance(item.get("unit_id"), str)
        )
        duplicates = sorted(unit_id for unit_id, count in counts.items() if count > 1)
        if duplicates:
            report.checks.append(
                {"rule": "batch_unique_ids", "status": "failed", "unit_ids": duplicates}
            )
    try:
        record = lg.load_batch(payload)
        if record.unit_count is not None and record.unit_count != len(record.units):
            raise lg.InvalidEntry("unit_count 与单元明细数量不一致")
    except (lg.LedgerError, TypeError, ValueError) as error:
        report.checks.append({"rule": "batch_structure", "status": "failed", "detail": str(error)})
        return report
    report.batch_id = record.batch_id
    report.batch_sha256 = lg.compute_batch_sha256(record)
    report.checks.append({"rule": "batch_structure", "status": "passed"})
    if ledger_path is None:
        report.status = "missing"
        report.classification = "unchecked"
        report.checks.append(
            {"rule": "cross_batch_ids", "status": "missing", "detail": "未提供现有台账"}
        )
        return report
    with _ledger_snapshot(Path(ledger_path)) as snapshot:
        report.ledger_mode = snapshot.mode
        fingerprints = snapshot.batch_sha256s(record.batch_id)
        if report.batch_sha256 in fingerprints:
            report.status = "passed"
            report.classification = "replay"
            report.checks.append(
                {"rule": "batch_identity", "status": "passed", "detail": "同批同指纹重放"}
            )
            return report
        if fingerprints:
            report.checks.append(
                {
                    "rule": "batch_identity",
                    "status": "failed",
                    "detail": "同批存在不同指纹",
                    "stored": fingerprints,
                }
            )
            return report
        report.checks.append({"rule": "batch_identity", "status": "passed", "detail": "新批次号"})
        if record.dataset is None or record.version is None:
            report.status = "missing"
            report.classification = "unchecked"
            report.checks.append(
                {
                    "rule": "version_change_rules",
                    "status": "missing",
                    "detail": "需提供 dataset 与 version",
                }
            )
            return report
        try:
            released = replace(record, state="released")
        except (lg.LedgerError, TypeError, ValueError) as error:
            report.checks.append(
                {"rule": "batch_structure", "status": "failed", "detail": str(error)}
            )
            return report
        current = {str(item["unit_id"]): item for item in snapshot.effective_units(record.dataset)}
        for unit in record.units:
            previous = current.get(unit.unit_id)
            report.units.append(
                {
                    "unit_id": unit.unit_id,
                    "content_sha256": unit.content_sha256,
                    "current_content_sha256": None
                    if previous is None
                    else previous["content_sha256"],
                }
            )
        for name, validate in (
            ("version_change_rules", snapshot._check_change_rules),
            ("cross_batch_ids", snapshot._check_ids),
        ):
            try:
                validate(snapshot._connection, released)
            except lg.LedgerError as error:
                report.checks.append({"rule": name, "status": "failed", "detail": str(error)})
            else:
                report.checks.append({"rule": name, "status": "passed"})
        if any(item["status"] == "failed" for item in report.checks):
            return report
        report.status = "passed"
        report.classification = (
            "legal_revision" if record.change_kind == "gold_revision" else "available"
        )
        return report
