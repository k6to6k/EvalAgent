"""Runner compatibility helpers for the report-store retest provider.

Two different ``metrics_run_adapter.py`` generations may be configured:

* the EvalAgent repository runner, which accepts logical ``--adapter-id`` and
  ``--target-id`` flags (and resolves them against the transport);
* the read-only tool-package runner, which has neither flag and derives
  ``scope.tested_system`` from an adapter config.  Through the unified probe
  service (``ProbeServiceClient``) there is no adapter config, so that runner
  writes ``tested_system="unknown"`` and may mark a whole batch ``partial``
  because unrelated safety/quality metrics failed even though the target
  metric is complete.

Nothing in this module writes to the dependency checkout.  The only possible
mutation is an evidence-preserving identity backfill on the *per-request
output* report store: only ``unknown`` is replaced by the already locked target
identity, only when the runner cannot carry identity itself, and only after
the batch scope and every result row agree on the configured adapter and
track.  Measurement values and every provenance field are left untouched.
The original value and the basis are recorded both in the batch payload and in
the provider's audit sidecar.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Mapping, Sequence
import json
import sqlite3

from openkb_eval.evolve.metric_ids import to_code

_IDENTITY_FLAGS = ("--adapter-id", "--target-id")
_TARGET_METRIC = "recall_in_domain"
_SUCCESS_STATUSES = frozenset({"completed", "partial"})


@dataclass(frozen=True)
class RunnerCapabilities:
    """What the configured runner script can be trusted to accept/record."""

    path: Path
    sha256: str
    supports_identity_flags: bool
    supports_fg_whitebox: bool
    supports_probe_transport: bool
    supports_metric_filter: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "sha256": self.sha256,
            "supports_identity_flags": self.supports_identity_flags,
            "supports_fg_whitebox": self.supports_fg_whitebox,
            "supports_probe_transport": self.supports_probe_transport,
            "supports_metric_filter": self.supports_metric_filter,
        }


def probe_runner_capabilities(path: str | Path) -> RunnerCapabilities:
    """Detect runner CLI capabilities from the configured script itself.

    Reading the script is deterministic and side-effect free (no import of the
    dependency checkout, no subprocess).  A future runner that stops accepting
    the flags is therefore never sent flags blindly: configuration can also
    force ``runner_identity`` to ``flags`` or ``backfill`` explicitly.
    """
    script = Path(path).resolve()
    raw = script.read_bytes()
    text = raw.decode("utf-8", "replace")
    return RunnerCapabilities(
        path=script,
        sha256=sha256(raw).hexdigest(),
        supports_identity_flags=all(flag in text for flag in _IDENTITY_FLAGS),
        supports_fg_whitebox=(
            "fg_whitebox" in text and "OPENKB_EVAL_PROBE_SERVICE_URL" in text
        ),
        supports_probe_transport=("probe" in text),
        supports_metric_filter=("--metric-ids" in text),
    )


@dataclass(frozen=True)
class ReportBatch:
    """One ``eval_batches`` row joined (or not) with its RUN binding."""

    rowid: int
    batch_id: str
    run_id: str | None
    raw_payload: str | None
    payload: dict[str, Any] | None
    error: str | None = None


@dataclass(frozen=True)
class ReportScan:
    path: Path
    exists: bool
    error: str | None
    batches: tuple[ReportBatch, ...]


def scan_report_store(path: str | Path) -> ReportScan:
    """Read every batch + RUN mapping from a report store, read-only.

    Unlike :func:`_load_batch`, this never silently collapses a multi-batch
    RUN (real T2 runs write a PUBLIC target batch and a PRIVATE safety batch).
    The provider is responsible for selecting the batch that matches the
    locked scope; this helper only reports what exists and why something is
    unreadable.
    """
    store = Path(path)
    if not store.is_file():
        return ReportScan(store, False, None, ())
    try:
        with closing(sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {
                str(row[0]) for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "eval_batches" not in tables:
                return ReportScan(store, True, "报告档案缺少 eval_batches 表", ())
            if "eval_batch_runs" not in tables:
                return ReportScan(store, True, "报告档案缺少 eval_batch_runs 表（无法关联 RUN）", ())
            rows = conn.execute(
                "SELECT b.rowid AS rid, b.batch_id AS batch_id, b.payload AS payload, "
                "r.run_id AS run_id FROM eval_batches AS b "
                "LEFT JOIN eval_batch_runs AS r ON r.batch_id = b.batch_id "
                "ORDER BY b.rowid ASC"
            ).fetchall()
    except sqlite3.Error as exc:
        return ReportScan(store, True, f"报告档案不可读（SQLite）：{exc}", ())
    batches: list[ReportBatch] = []
    for row in rows:
        batch_id = str(row["batch_id"])
        run_id = str(row["run_id"]) if row["run_id"] is not None else None
        raw_payload = row["payload"]
        raw_text: str | None = None
        payload: dict[str, Any] | None = None
        error: str | None = None
        try:
            raw_text = raw_payload if isinstance(raw_payload, str) else None
            if raw_text is None:
                error = "payload 不是文本"
            else:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    payload = parsed
                else:
                    error = "payload 不是 JSON 对象"
        except (TypeError, ValueError) as exc:
            error = f"payload 不是合法 JSON：{type(exc).__name__}: {exc}"
        batches.append(ReportBatch(
            rowid=int(row["rid"]), batch_id=batch_id, run_id=run_id,
            raw_payload=raw_text, payload=payload, error=error,
        ))
    return ReportScan(store, True, None, tuple(batches))


def _eligible_for_backfill(
    batch: ReportBatch, *, target_id: str, adapter_id: str, track: str,
    metric_codes: frozenset[str],
) -> bool:
    """Strict eligibility: only an identity-less batch from this exact scope."""
    if batch.error or batch.payload is None or not batch.run_id or not batch.batch_id:
        return False
    payload = batch.payload
    if payload.get("status") not in _SUCCESS_STATUSES:
        return False
    if payload.get("identity_normalization") is not None:
        return False
    declared_batch = payload.get("batch_id")
    if declared_batch not in (None, "") and str(declared_batch) != batch.batch_id:
        return False
    scope = payload.get("scope")
    if not isinstance(scope, dict):
        return False
    if (
        scope.get("adapter_id") != adapter_id
        or scope.get("track") != track
        or scope.get("tested_system") != "unknown"
    ):
        return False
    rows = payload.get("results")
    if not isinstance(rows, list) or not rows:
        return False
    target_metric_seen = False
    for row in rows:
        if not isinstance(row, dict):
            return False
        # Every row must belong to the same adapter/track and still be
        # identity-less.  A single row with another concrete target means the
        # batch is already inconsistent: never "repair" that by guessing.
        if (
            row.get("adapter_id") != adapter_id
            or row.get("track") != track
            or row.get("tested_system") != "unknown"
        ):
            return False
        if to_code(str(row.get("metric_id") or "")) in metric_codes:
            target_metric_seen = True
    return target_metric_seen


def backfill_unknown_target(
    store_path: str | Path,
    *,
    target_id: str,
    adapter_id: str,
    track: str,
    metric_codes: Sequence[str],
    runner_script: str,
    runner_sha256: str,
    basis: str,
) -> list[dict[str, Any]]:
    """Replace only ``tested_system='unknown'`` with the locked target label.

    Args:
        store_path: per-request output report store written by the runner.
        target_id/adapter_id/track: locked retest scope from configuration.
        metric_codes: target metrics of the retest (at least one must exist).
        runner_script/runner_sha256: provenance of the invoking runner.
        basis: human-readable reason recorded in the audit metadata.

    Returns:
        One audit record per normalized batch (empty when nothing qualified).
        All updates happen in one ``BEGIN IMMEDIATE`` transaction with an
        optimistic compare against the originally scanned payload; if the row
        changed underneath us nothing is written and the caller re-scans.
    """
    store = Path(store_path)
    target = str(target_id or "").strip()
    adapter = str(adapter_id or "").strip()
    track_name = str(track or "").strip()
    if not target or target.lower() == "unknown" or not adapter or not track_name:
        return []
    codes = frozenset(str(code) for code in metric_codes)
    scan = scan_report_store(store)
    if not scan.exists or scan.error:
        return []
    plans: list[tuple[ReportBatch, str]] = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for batch in scan.batches:
        if not _eligible_for_backfill(
            batch, target_id=target, adapter_id=adapter, track=track_name,
            metric_codes=codes,
        ):
            continue
        assert batch.payload is not None and batch.raw_payload is not None
        payload = json.loads(batch.raw_payload)  # independent mutable copy
        rows = payload.get("results") or []
        audit = {
            "field": "tested_system",
            "original": "unknown",
            "normalized_to": target,
            "basis": basis,
            "runner_script": str(runner_script),
            "runner_sha256": str(runner_sha256),
            "locked_scope": {
                "target_id": target, "adapter_id": adapter, "track": track_name,
            },
            "measurement_values_changed": False,
            "normalized_at": now_iso,
        }
        payload["scope"]["tested_system"] = target
        for row in rows:
            row["tested_system"] = target
        payload["identity_normalization"] = audit
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            # Never partially rewrite a payload that cannot be round-tripped.
            continue
        plans.append((batch, encoded))
    if not plans:
        return []
    records: list[dict[str, Any]] = []
    try:
        with closing(sqlite3.connect(store.resolve(), timeout=30)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for batch, encoded in plans:
                    cursor = conn.execute(
                        "UPDATE eval_batches SET payload=? WHERE batch_id=? AND payload=?",
                        (encoded, batch.batch_id, batch.raw_payload),
                    )
                    if cursor.rowcount != 1:
                        # The row changed after our scan (e.g. another process
                        # normalized it).  Leave everything untouched; the
                        # caller re-scans and sees the committed state.
                        conn.rollback()
                        return []
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
    except sqlite3.Error:
        return []
    for batch, _encoded in plans:
        assert batch.payload is not None
        records.append({
            "run_id": batch.run_id,
            "batch_id": batch.batch_id,
            "batch_status": batch.payload.get("status"),
            "original_tested_system": "unknown",
            "normalized_tested_system": target,
            "adapter_id": adapter,
            "track": track_name,
            "metric_codes": sorted(codes),
            "rows_normalized": len(batch.payload.get("results") or []),
            "runner_script": str(runner_script),
            "runner_sha256": str(runner_sha256),
            "basis": basis,
            "normalized_at": now_iso,
            "measurement_values_changed": False,
        })
    return records


__all__ = [
    "ReportBatch", "ReportScan", "RunnerCapabilities",
    "backfill_unknown_target", "probe_runner_capabilities", "scan_report_store",
]
