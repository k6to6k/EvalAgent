"""Project latest evaluation batches into the EvalAgent management store.

The latest console records flattened results as JSON payloads in
``eval/report_store.db``.  The EvalAgent management API reads the v1.3
``run`` / ``run_metric`` / ``run_log`` tables.  This module is a small,
idempotent read-only bridge between those two representations.

Only the run-history view is synchronised here.  Agent-originated events,
change requests and evolution records stay in the management DB.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

_OPERATOR = "latest-report-store"
_RUN_STATUSES = {"queued", "running", "paused", "completed", "failed", "partial"}
_LEVELS = {"T0", "T1", "T2", "T3"}
_UNITS = {"ratio", "count", "ms"}
_TRACKS = {"PUBLIC", "PRIVATE"}
_REPORT_STATUSES = {
    "generated": "published",
    "awaiting_agent": "pending_review",
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC)


def _get_system_id(connection: sqlite3.Connection, tested_system: str, now: str) -> int:
    code = f"latest-report:{tested_system}"
    connection.execute(
        "INSERT OR IGNORE INTO system"
        "(system_code, name, description, status, operator, created_at, updated_at) "
        "VALUES (?, ?, ?, 'active', ?, ?, ?)",
        (code, tested_system[:64] or "unknown", "synced from latest report store", _OPERATOR, now, now),
    )
    row = connection.execute("SELECT id FROM system WHERE system_code = ?", (code,)).fetchone()
    assert row is not None
    return int(row[0])


def _get_adapter_id(
    connection: sqlite3.Connection,
    *,
    tested_system: str,
    adapter_ref: str,
    capability: dict[str, Any],
    now: str,
) -> tuple[int, str, str]:
    system_id = _get_system_id(connection, tested_system, now)
    code = f"latest-report:{tested_system}/{adapter_ref}"
    name = f"{tested_system} / {adapter_ref}"
    mode = str(capability.get("mode") or "blackbox")
    if mode not in ("blackbox", "greybox", "whitebox"):
        mode = "blackbox"
    probes = capability.get("probes")
    version = capability.get("probe_version")
    connection.execute(
        "INSERT OR IGNORE INTO adapter"
        "(adapter_code, system_id, name, mode, version, endpoint, token_configured, "
        "probes_available, negotiation_status, status, operator, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, '', 0, ?, 'done', 'active', ?, ?, ?)",
        (
            code,
            system_id,
            name,
            mode,
            str(version) if version else None,
            json.dumps(probes if probes is not None else [], ensure_ascii=False),
            _OPERATOR,
            now,
            now,
        ),
    )
    row = connection.execute("SELECT id FROM adapter WHERE adapter_code = ?", (code,)).fetchone()
    assert row is not None
    return int(row[0]), code, name


def _get_dataset_id(
    connection: sqlite3.Connection,
    *,
    dataset_id: str,
    version: str,
    track: str,
    selected_count: int,
    now: str,
) -> int:
    is_security = dataset_id.upper().startswith("SEC")
    dimension = "security" if is_security else "quality"
    group_name = "security" if is_security else (
        "retrieval_qa" if dataset_id.upper().startswith("QA") else "quality"
    )
    normalized_track = track.upper() if track.upper() in _TRACKS else "PRIVATE"
    connection.execute(
        "INSERT OR IGNORE INTO dataset"
        "(dataset_code, version, name, dimension, track, group_name, total_cases, "
        "annotated_cases, pending_cases, leak_check_hits, deleted_cases, is_current, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 1, ?, ?)",
        (
            dataset_id,
            version,
            dataset_id,
            dimension,
            normalized_track,
            group_name,
            max(selected_count, 0),
            max(selected_count, 0),
            now,
            now,
        ),
    )
    row = connection.execute(
        "SELECT id FROM dataset WHERE dataset_code = ? AND version = ?",
        (dataset_id, version),
    ).fetchone()
    if row is None:
        # The management v1.3 schema keeps only one current version per
        # dataset_code (a partial unique index).  The run's exact version is
        # still written to run_dataset.dataset_version; point the FK at the
        # existing dataset identity row instead of losing the whole batch.
        row = connection.execute(
            "SELECT id FROM dataset WHERE dataset_code = ? ORDER BY is_current DESC, id LIMIT 1",
            (dataset_id,),
        ).fetchone()
    assert row is not None
    return int(row[0])


_ORIGIN_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS management_run_origin ("
    "run_id INTEGER PRIMARY KEY REFERENCES run(id) ON DELETE CASCADE, "
    "batch_id TEXT NOT NULL, request_id TEXT, task_id TEXT, proposal_ref TEXT, "
    "cycle_id TEXT, purpose TEXT, source_report_store TEXT, synced_at TEXT NOT NULL, "
    "extra_json TEXT)"
)


def _record_origin(
    connection: sqlite3.Connection, *, run_id: int, batch_id: str,
    context: Mapping[str, Any] | None, now: str,
) -> None:
    """Persist where a synced management RUN came from (idempotent)."""
    connection.execute(_ORIGIN_SCHEMA)
    ctx = dict(context or {})
    known = {
        "request_id", "task_id", "proposal_ref", "cycle_id", "purpose",
        "source_report_store",
    }
    extra = {k: v for k, v in ctx.items() if k not in known}
    connection.execute(
        "INSERT INTO management_run_origin(run_id, batch_id, request_id, task_id, "
        "proposal_ref, cycle_id, purpose, source_report_store, synced_at, extra_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(run_id) DO UPDATE SET "
        "batch_id=excluded.batch_id, request_id=COALESCE(excluded.request_id, management_run_origin.request_id), "
        "task_id=COALESCE(excluded.task_id, management_run_origin.task_id), "
        "proposal_ref=COALESCE(excluded.proposal_ref, management_run_origin.proposal_ref), "
        "cycle_id=COALESCE(excluded.cycle_id, management_run_origin.cycle_id), "
        "purpose=COALESCE(excluded.purpose, management_run_origin.purpose), "
        "source_report_store=COALESCE(excluded.source_report_store, management_run_origin.source_report_store), "
        "synced_at=excluded.synced_at, extra_json=COALESCE(excluded.extra_json, management_run_origin.extra_json)",
        (
            int(run_id), str(batch_id), ctx.get("request_id"), ctx.get("task_id"),
            ctx.get("proposal_ref"), ctx.get("cycle_id"), ctx.get("purpose"),
            ctx.get("source_report_store"), now,
            json.dumps(extra, ensure_ascii=False, default=str) if extra else None,
        ),
    )


def _sync_batch(
    connection: sqlite3.Connection, batch_id: str, payload: dict[str, Any], now: str,
    *, context: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    existing = connection.execute("SELECT id FROM run WHERE run_code = ?", (batch_id,)).fetchone()
    if existing is not None:
        if context:
            _record_origin(
                connection, run_id=int(existing[0]), batch_id=batch_id,
                context=context, now=now,
            )
        return {"runs": 0, "skipped": 1, "metrics": 0, "datasets": 0}

    scope = payload.get("scope") or {}
    results = payload.get("results") or []
    if not isinstance(results, list):
        results = []
    tested_system = str(scope.get("tested_system") or "unknown")
    adapter_ref = str(scope.get("adapter_id") or "unknown")
    capability = payload.get("capability") if isinstance(payload.get("capability"), dict) else {}
    adapter_id, adapter_code, adapter_name = _get_adapter_id(
        connection,
        tested_system=tested_system,
        adapter_ref=adapter_ref,
        capability=capability,
        now=now,
    )

    first_prov = {}
    if results and isinstance(results[0], dict):
        first_prov = results[0].get("provenance") or {}
    level = str(first_prov.get("trigger_level") or "T0")
    if level not in _LEVELS:
        level = "T0"
    run_status = str(payload.get("status") or "completed")
    if run_status not in _RUN_STATUSES:
        run_status = "completed"
    started_at = payload.get("started_at")
    finished_at = payload.get("finished_at")
    created_at = started_at or finished_at or now
    started_dt = _parse_ts(started_at)
    finished_dt = _parse_ts(finished_at)
    duration_ms = None
    if started_dt is not None and finished_dt is not None:
        duration_ms = max(int((finished_dt - started_dt).total_seconds() * 1000), 0)

    metric_done = sum(1 for r in results if isinstance(r, dict) and r.get("value") is not None)
    cursor = connection.execute(
        "INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, "
        "level, trigger_mode, status, report_format, progress, metric_total, metric_done, "
        "eta_seconds, llm_call_count, llm_call_limit, waiting_reason, error_message, "
        "started_at, finished_at, duration_ms, operator, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'manual', ?, 'markdown', ?, ?, ?, NULL, 0, 0, NULL, NULL, "
        "?, ?, ?, ?, ?)",
        (
            batch_id,
            adapter_id,
            adapter_code,
            adapter_name,
            level,
            run_status,
            1.0 if run_status == "completed" else 0.0,
            len(results),
            metric_done,
            started_at,
            finished_at,
            duration_ms,
            _OPERATOR,
            created_at,
        ),
    )
    run_id = int(cursor.lastrowid)
    created_dt = _parse_ts(created_at) or datetime.now(UTC)
    connection.execute(
        "INSERT INTO management_run_meta(run_id, created_ts, request_id, idempotency_key) "
        "VALUES (?, ?, ?, NULL)",
        (run_id, created_dt.timestamp(), f"sync-report-store:{batch_id}"),
    )
    if context:
        _record_origin(
            connection, run_id=run_id, batch_id=batch_id, context=context, now=now,
        )
    connection.execute(
        "INSERT INTO run_log(run_id, seq, ts, probe, level, message) "
        "VALUES (?, 1, ?, NULL, 'info', ?)",
        (run_id, created_at, f"同步自最新项目 eval/report_store.db 的评测批次 {batch_id}"),
    )

    seen_metrics: set[str] = set()
    run_datasets: dict[tuple[str, str], int] = {}
    metric_count = 0
    for result in results:
        if not isinstance(result, dict):
            continue
        metric_code = str(result.get("metric_id") or "").strip()
        if not metric_code or metric_code in seen_metrics:
            continue
        seen_metrics.add(metric_code)
        value = result.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            value = None
        status = str(result.get("status") or "")
        reason = result.get("reason")
        confidence = result.get("confidence_interval") or {}
        sample = result.get("sample") or {}
        unit = str(result.get("unit") or "ratio")
        if unit not in _UNITS:
            unit = "ratio"
        ci_lower = confidence.get("lower") if isinstance(confidence, dict) else None
        ci_upper = confidence.get("upper") if isinstance(confidence, dict) else None
        ci_level = confidence.get("level") if isinstance(confidence, dict) else None
        status_light = "na" if value is None or status in ("na", "failed") else (
            "trend" if status == "observation" else "green"
        )
        provenance = result.get("provenance")
        connection.execute(
            "INSERT OR IGNORE INTO run_metric(run_id, metric_code, value, value_unit, "
            "ci_lower, ci_upper, ci_level, sample_size, failed_count, target_value, "
            "delta_value, status_light, light_reason, na_reason, na_recover_hint, "
            "caliber_json, judge_calls, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, NULL, ?, 0, ?)",
            (
                run_id,
                metric_code,
                value,
                unit,
                ci_lower,
                ci_upper,
                ci_level,
                int(sample.get("valid_count") or sample.get("total_count") or 0),
                int(sample.get("excluded_count") or 0),
                status_light,
                reason if status_light != "na" else None,
                (str(reason) if reason else f"latest report status={status or 'unknown'}") if status_light == "na" else None,
                json.dumps(
                    {"source": _OPERATOR, "provenance": provenance},
                    ensure_ascii=False,
                    default=str,
                ),
                finished_at or now,
            ),
        )
        metric_count += 1

        datasets = result.get("datasets") or []
        if isinstance(datasets, list):
            result_track = str(result.get("track") or scope.get("track") or "")
            for item in datasets:
                if not isinstance(item, dict):
                    continue
                dataset_code = str(item.get("dataset_id") or "").strip()
                version = str(item.get("version") or "unknown")
                if not dataset_code:
                    continue
                key = (dataset_code, version)
                if key not in run_datasets:
                    selected = int(item.get("selected_count") or 0)
                    ds_id = _get_dataset_id(
                        connection,
                        dataset_id=dataset_code,
                        version=version,
                        track=result_track,
                        selected_count=selected,
                        now=now,
                    )
                    dataset_status = "completed" if run_status == "completed" else (
                        "na" if run_status in ("partial", "failed") else "running"
                    )
                    connection.execute(
                        "INSERT INTO run_dataset(run_id, dataset_id, dataset_code, "
                        "dataset_version, case_total, case_done, status) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            run_id,
                            ds_id,
                            dataset_code,
                            version,
                            selected,
                            selected if run_status == "completed" else 0,
                            dataset_status,
                        ),
                    )
                    run_datasets[key] = selected

    return {
        "runs": 1,
        "skipped": 0,
        "metrics": metric_count,
        "datasets": len(run_datasets),
    }


def _sync_report(connection: sqlite3.Connection, report_code: str, created: str, payload: dict[str, Any], now: str) -> bool:
    if connection.execute(
        "SELECT 1 FROM report WHERE report_code = ?", (report_code,)
    ).fetchone() is not None:
        return False
    report_type = str(payload.get("type") or "")
    if report_type not in {"R1", "R2", "R3", "R4", "R5", "R6"}:
        return False
    tested_system = str(payload.get("tested_system") or "unknown")
    adapter_ref = str(payload.get("adapter_id") or "unknown")
    adapter_id, _, _ = _get_adapter_id(
        connection,
        tested_system=tested_system,
        adapter_ref=adapter_ref,
        capability={},
        now=now,
    )
    run_id = None
    source_batches = payload.get("source_batch_ids") or []
    if isinstance(source_batches, list):
        for batch in source_batches:
            row = connection.execute(
                "SELECT id FROM run WHERE run_code = ?", (str(batch),)
            ).fetchone()
            if row is not None:
                run_id = int(row[0])
                break
    summary = payload.get("summary")
    if not isinstance(summary, str):
        summary = json.dumps(summary, ensure_ascii=False, default=str) if summary is not None else None
    period = None
    start, end = payload.get("period_start"), payload.get("period_end")
    if start and end:
        period = f"{start}/{end}"
    elif isinstance(payload.get("period"), str):
        period = payload["period"]
    verdict = payload.get("verdict") if isinstance(payload.get("verdict"), str) else None
    status = _REPORT_STATUSES.get(str(payload.get("status") or ""), "draft")
    created_at = str(created or payload.get("generated_at") or now)
    title = str(payload.get("title") or f"{report_type} report")
    connection.execute(
        "INSERT OR IGNORE INTO report(report_code, report_type, title, period, adapter_id, "
        "run_id, verdict, summary, content_format, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'markdown', ?, ?)",
        (report_code, report_type, title, period, adapter_id, run_id, verdict, summary, status, created_at),
    )
    return True


def sync_latest_runs(
    connection: sqlite3.Connection,
    report_store_path: str | Path,
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    """Import latest report-store batches into an already-initialized v1.3 DB.

    The function is a no-op when the report store is missing and skips existing
    run codes so console restarts do not duplicate rows.
    """
    source_path = Path(report_store_path)
    summary = {
        "runs": 0, "skipped": 0, "metrics": 0, "datasets": 0, "errors": 0,
        "reports": 0, "reports_skipped": 0, "report_errors": 0,
    }
    if not source_path.is_file():
        return summary

    source = sqlite3.connect(str(source_path))
    source.row_factory = sqlite3.Row
    try:
        rows = source.execute("SELECT batch_id, payload FROM eval_batches ORDER BY rowid").fetchall()
        source_tables = {
            str(item[0]) for item in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        report_rows = (
            source.execute(
                "SELECT id, created, payload FROM report_snapshots ORDER BY rowid"
            ).fetchall()
            if "report_snapshots" in source_tables else []
        )
    finally:
        source.close()

    now = _now_iso()
    for row in rows:
        batch_id = str(row["batch_id"])
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("batch payload 不是 JSON 对象")
            with connection:
                stats = _sync_batch(
                    connection, batch_id, payload, now, context=context,
                )
            for key in ("runs", "skipped", "metrics", "datasets"):
                summary[key] += int(stats[key])
        except Exception:
            connection.rollback()
            summary["errors"] += 1
    for row in report_rows:
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("report payload 不是 JSON 对象")
            with connection:
                inserted = _sync_report(
                    connection, str(row["id"]), str(row["created"]), payload, now
                )
            summary["reports" if inserted else "reports_skipped"] += 1
        except Exception:
            connection.rollback()
            summary["report_errors"] += 1
    return summary


__all__ = ["sync_latest_runs"]
