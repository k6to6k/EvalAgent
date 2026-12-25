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
import os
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

SYNC_RUN_REQUEST_PREFIX = "sync-report-store:"
_ORIGIN_FIELDS = (
    "request_id", "task_id", "proposal_ref", "cycle_id", "purpose",
    "source_report_store",
)
# ``note`` is a request annotation and is not part of the source identity.
_EXTRA_CONFLICT_IGNORE = frozenset({
    "note", "retest_request_id", "relocated", "source_report_store_actual",
})


class SyncConflict(RuntimeError):
    """A target batch already has a different authoritative source."""

    def __init__(self, message: str, *, conflicts: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts or [])


def _normalized_source(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.abspath(text))
    except (OSError, ValueError):
        return text


def _same_field(field: str, left: Any, right: Any) -> bool:
    if field == "source_report_store":
        return _normalized_source(left) == _normalized_source(right)
    return str(left) == str(right)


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
) -> str:
    """Persist where a synced management RUN came from without overwriting it.

    Returns ``inserted``/``updated``/``unchanged``.  A non-empty field that
    differs from the existing origin raises :class:`SyncConflict`; the caller
    must not overwrite older evidence with a new request/cycle.  Missing
    fields are filled (legacy rows that predate origin tracking), while
    identical replays are a strict no-op.
    """
    connection.execute(_ORIGIN_SCHEMA)
    ctx = dict(context or {})
    known = {
        "request_id", "task_id", "proposal_ref", "cycle_id", "purpose",
        "source_report_store",
    }
    extra = {k: v for k, v in ctx.items() if k not in known}
    existing = connection.execute(
        "SELECT * FROM management_run_origin WHERE run_id = ?", (int(run_id),),
    ).fetchone()
    if existing is None:
        connection.execute(
            "INSERT INTO management_run_origin(run_id, batch_id, request_id, task_id, "
            "proposal_ref, cycle_id, purpose, source_report_store, synced_at, extra_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                int(run_id), str(batch_id), ctx.get("request_id"), ctx.get("task_id"),
                ctx.get("proposal_ref"), ctx.get("cycle_id"), ctx.get("purpose"),
                ctx.get("source_report_store"), now,
                json.dumps(extra, ensure_ascii=False, default=str) if extra else None,
            ),
        )
        return "inserted"

    conflicts: list[dict[str, Any]] = []
    if str(existing["batch_id"] or "") != str(batch_id):
        conflicts.append({
            "field": "batch_id", "existing": existing["batch_id"], "incoming": batch_id,
        })
    for field in _ORIGIN_FIELDS:
        old_value = existing[field]
        new_value = ctx.get(field)
        if (
            str(old_value or "").strip() and str(new_value or "").strip()
            and not _same_field(field, old_value, new_value)
        ):
            conflicts.append({
                "field": field, "existing": old_value, "incoming": new_value,
            })
    try:
        old_extra = json.loads(existing["extra_json"] or "{}")
        if not isinstance(old_extra, dict):
            old_extra = {}
    except (TypeError, ValueError):
        old_extra = {}
    for key, new_value in extra.items():
        if key in _EXTRA_CONFLICT_IGNORE:
            continue
        old_value = old_extra.get(key)
        old_empty = old_value is None or old_value == "" or old_value == [] or old_value == {}
        new_empty = new_value is None or new_value == "" or new_value == [] or new_value == {}
        if not old_empty and not new_empty and old_value != new_value:
            conflicts.append({
                "field": f"extra.{key}", "existing": old_value, "incoming": new_value,
            })
    if conflicts:
        raise SyncConflict(
            "management_run_origin 来源冲突：" + ", ".join(str(c["field"]) for c in conflicts),
            conflicts=conflicts,
        )

    updates: dict[str, Any] = {}
    for field in _ORIGIN_FIELDS:
        old_value = existing[field]
        new_value = ctx.get(field)
        if not str(old_value or "").strip() and str(new_value or "").strip():
            updates[field] = new_value
    merged_extra = dict(old_extra)
    extra_changed = False
    for key, new_value in extra.items():
        if key in _EXTRA_CONFLICT_IGNORE:
            continue
        old_value = merged_extra.get(key)
        old_empty = old_value is None or old_value == "" or old_value == [] or old_value == {}
        new_empty = new_value is None or new_value == "" or new_value == [] or new_value == {}
        if old_empty and not new_empty:
            merged_extra[key] = new_value
            extra_changed = True
    if not updates and not extra_changed:
        return "unchanged"
    set_parts = [f"{field} = ?" for field in updates]
    params: list[Any] = list(updates.values())
    if extra_changed:
        set_parts.append("extra_json = ?")
        params.append(json.dumps(merged_extra, ensure_ascii=False, default=str))
    set_parts.append("synced_at = ?")
    params.append(now)
    params.append(int(run_id))
    connection.execute(
        f"UPDATE management_run_origin SET {', '.join(set_parts)} WHERE run_id = ?",
        tuple(params),
    )
    return "updated"


def _sync_batch(
    connection: sqlite3.Connection, batch_id: str, payload: dict[str, Any], now: str,
    *, context: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    existing = connection.execute("SELECT id FROM run WHERE run_code = ?", (batch_id,)).fetchone()
    if existing is not None:
        run_id = int(existing[0])
        run_row = connection.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        expected_status = str(payload.get("status") or "completed")
        if expected_status not in _RUN_STATUSES:
            expected_status = "completed"
        if run_row is None:
            raise SyncConflict(f"管理 RUN {batch_id} 在查询后消失")
        if str(run_row["status"] or "") != expected_status:
            raise SyncConflict(
                f"管理 RUN {batch_id} 状态与来源批次冲突："
                f"existing={run_row['status']!r} incoming={expected_status!r}",
                conflicts=[{
                    "field": "run.status", "existing": run_row["status"],
                    "incoming": expected_status,
                }],
            )
        origin_status = "not_applicable"
        meta_status = "not_applicable"
        if context:
            expected_meta_request = f"{SYNC_RUN_REQUEST_PREFIX}{batch_id}"
            meta = connection.execute(
                "SELECT * FROM management_run_meta WHERE run_id = ?", (run_id,),
            ).fetchone()
            if meta is not None:
                if meta["deleted_at"] is not None:
                    raise SyncConflict(
                        f"管理 RUN {batch_id} 的同步元数据已软删除，拒绝复用",
                        conflicts=[{
                            "field": "management_run_meta.deleted_at",
                            "existing": meta["deleted_at"], "incoming": "active",
                        }],
                    )
                existing_request = str(meta["request_id"] or "")
                if existing_request and existing_request != expected_meta_request:
                    raise SyncConflict(
                        f"管理 RUN {batch_id} 的 management_run_meta.request_id 与同步身份冲突："
                        f"existing={existing_request!r} expected={expected_meta_request!r}",
                        conflicts=[{
                            "field": "management_run_meta.request_id",
                            "existing": existing_request, "incoming": expected_meta_request,
                        }],
                    )
            origin_status = _record_origin(
                connection, run_id=run_id, batch_id=batch_id, context=context, now=now,
            )
            if meta is None:
                created_dt = (
                    _parse_ts(run_row["created_at"]) or _parse_ts(run_row["started_at"])
                    or datetime.now(UTC)
                )
                connection.execute(
                    "INSERT INTO management_run_meta(run_id, created_ts, request_id, idempotency_key) "
                    "VALUES (?, ?, ?, NULL)",
                    (run_id, created_dt.timestamp(), expected_meta_request),
                )
                meta_status = "inserted"
            elif not str(meta["request_id"] or ""):
                connection.execute(
                    "UPDATE management_run_meta SET request_id = ? WHERE run_id = ?",
                    (expected_meta_request, run_id),
                )
                meta_status = "filled"
            else:
                meta_status = "unchanged"
        return {
            "runs": 0, "skipped": 1, "metrics": 0, "datasets": 0,
            "origin": origin_status, "meta": meta_status,
        }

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
    existing = connection.execute(
        "SELECT id, run_id FROM report WHERE report_code = ?", (report_code,)
    ).fetchone()
    if existing is not None:
        # Repair a legacy orphan: a report imported while its RUN projection
        # was missing stays without run_id.  Later successful target sync may
        # link it; never reassign a report already linked to another run.
        if existing["run_id"] is None:
            linked_run = None
            source_batches = payload.get("source_batch_ids") or []
            if isinstance(source_batches, list):
                for batch in source_batches:
                    row = connection.execute(
                        "SELECT id FROM run WHERE run_code = ?", (str(batch),)
                    ).fetchone()
                    if row is not None:
                        linked_run = int(row[0])
                        break
            if linked_run is not None:
                connection.execute(
                    "UPDATE report SET run_id = ? WHERE id = ? AND run_id IS NULL",
                    (linked_run, int(existing["id"])),
                )
                return True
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


def verify_management_projection(
    connection: sqlite3.Connection,
    batch_id: str,
    context: Mapping[str, Any] | None,
    *,
    expected_status: str | None = None,
) -> dict[str, Any]:
    """Verify run / management_run_meta / management_run_origin agree.

    This is the write-side counterpart of the closeout binding: a management
    RUN only counts as synced when the projection, its sync metadata and its
    origin all point to the same batch/request/task/cycle/purpose.
    """
    result: dict[str, Any] = {
        "batch_id": batch_id, "target_synced": False, "consistent": False,
        "run_db_id": None, "run_code": None, "run_status": None,
        "meta_ok": False, "origin_ok": False, "issues": [],
    }
    ctx = dict(context or {})
    run_row = connection.execute(
        "SELECT * FROM run WHERE run_code = ? ORDER BY id LIMIT 1", (batch_id,),
    ).fetchone()
    if run_row is None:
        result["issues"].append({"field": "run", "reason": "missing_run"})
        return result
    run_id = int(run_row["id"])
    result.update({
        "run_db_id": run_id, "run_code": run_row["run_code"],
        "run_status": run_row["status"],
    })
    if expected_status is not None and str(run_row["status"]) != expected_status:
        result["issues"].append({
            "field": "run.status", "existing": run_row["status"],
            "expected": expected_status,
        })

    expected_meta_request = f"{SYNC_RUN_REQUEST_PREFIX}{batch_id}"
    meta = connection.execute(
        "SELECT * FROM management_run_meta WHERE run_id = ?", (run_id,),
    ).fetchone()
    if meta is None:
        result["issues"].append({"field": "management_run_meta", "reason": "missing_meta"})
    elif meta["deleted_at"] is not None:
        result["issues"].append({
            "field": "management_run_meta.deleted_at", "existing": meta["deleted_at"],
        })
    elif str(meta["request_id"] or "") != expected_meta_request:
        result["issues"].append({
            "field": "management_run_meta.request_id",
            "existing": meta["request_id"], "expected": expected_meta_request,
        })
    else:
        result["meta_ok"] = True

    origin = connection.execute(
        "SELECT * FROM management_run_origin WHERE run_id = ?", (run_id,),
    ).fetchone()
    if origin is None:
        result["issues"].append({"field": "management_run_origin", "reason": "missing_origin"})
    else:
        origin_ok = True
        if str(origin["batch_id"] or "") != str(batch_id):
            origin_ok = False
            result["issues"].append({
                "field": "management_run_origin.batch_id",
                "existing": origin["batch_id"], "expected": batch_id,
            })
        for field in _ORIGIN_FIELDS:
            existing_value = origin[field]
            expected_value = ctx.get(field)
            if str(expected_value or "").strip() and not _same_field(
                field, existing_value, expected_value,
            ):
                origin_ok = False
                result["issues"].append({
                    "field": f"management_run_origin.{field}",
                    "existing": existing_value, "expected": expected_value,
                })
        result["origin_ok"] = origin_ok
    result["target_synced"] = bool(result["meta_ok"] and result["origin_ok"] and not any(
        item["field"] == "run" or item["field"] == "run.status"
        for item in result["issues"]
    ))
    result["consistent"] = result["target_synced"]
    return result


def _report_targets_batch(payload: Mapping[str, Any], batch_id: str) -> bool | None:
    """Return True/False when a report declares source batches; None if unknown."""
    raw = payload.get("source_batch_ids")
    if raw is None:
        raw = payload.get("source_batches")
    if isinstance(raw, str):
        return raw == batch_id
    if isinstance(raw, list):
        if not raw:
            return None
        return any(str(item) == batch_id for item in raw)
    return None


def sync_latest_runs(
    connection: sqlite3.Connection,
    report_store_path: str | Path,
    *,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Import latest report-store batches into an already-initialized v1.3 DB.

    Without ``context`` this keeps the historical full-library import.  With a
    request context (N1/N2) it is a **targeted projection**: only the
    ledger-locked batch, its linked reports and its origin are written.  Other
    batches in the same per-request store (PRIVATE, a later PUBLIC retry) are
    never assigned the current request/task/proposal/cycle.
    """
    source_path = Path(report_store_path)
    summary: dict[str, Any] = {
        "runs": 0, "skipped": 0, "metrics": 0, "datasets": 0, "errors": 0,
        "reports": 0, "reports_skipped": 0, "report_errors": 0,
        "conflicts": 0, "reports_out_of_scope": 0, "reports_deferred": 0,
        "errors_detail": [], "report_errors_detail": [], "conflicts_detail": [],
    }
    target_batch = ""
    target_run: str | None = None
    targeted = context is not None
    if targeted:
        summary.update({
            "mode": "targeted", "target_batch_id": None, "target_selected": False,
            "target_synced": False, "target_consistent": False,
            "target_run_db_id": None, "state": "failed", "ok": False,
        })
        target_batch = str(context.get("batch_id") or "").strip()
        target_run = str(context.get("run_id") or "").strip() or None
        summary["target_batch_id"] = target_batch or None
        if not target_batch:
            summary["errors"] = 1
            summary["errors_detail"].append({
                "kind": "target_missing", "message": "携带 context 但缺少目标 batch_id",
            })
            return summary
        declared_source = context.get("source_report_store")
        if (
            str(declared_source or "").strip()
            and _normalized_source(declared_source) != _normalized_source(source_path)
        ):
            actual_declared = context.get("source_report_store_actual")
            relocated_ok = bool(
                context.get("relocated")
                and str(actual_declared or "").strip()
                and _normalized_source(actual_declared) == _normalized_source(source_path)
            )
            if not relocated_ok:
                summary["errors"] = 1
                summary["errors_detail"].append({
                    "kind": "source_mismatch", "expected": str(declared_source),
                    "actual": str(source_path),
                })
                return summary
    if not source_path.is_file():
        if targeted:
            summary["errors"] = 1
            summary["errors_detail"].append({
                "kind": "source_missing", "path": str(source_path),
            })
        return summary

    source = sqlite3.connect(str(source_path))
    source.row_factory = sqlite3.Row
    try:
        source_tables = {
            str(item[0]) for item in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        rows = (
            source.execute("SELECT batch_id, payload FROM eval_batches ORDER BY rowid").fetchall()
            if "eval_batches" in source_tables else []
        )
        batch_runs: dict[str, str] = {}
        if "eval_batch_runs" in source_tables:
            for item in source.execute(
                "SELECT batch_id, run_id FROM eval_batch_runs ORDER BY rowid"
            ).fetchall():
                batch_runs[str(item[0])] = str(item[1])
        report_rows = (
            source.execute(
                "SELECT id, created, payload FROM report_snapshots ORDER BY rowid"
            ).fetchall()
            if "report_snapshots" in source_tables else []
        )
    finally:
        source.close()

    if targeted and target_run:
        actual_run = batch_runs.get(target_batch)
        if actual_run is not None and actual_run != target_run:
            summary["errors"] = 1
            summary["errors_detail"].append({
                "kind": "run_mismatch", "batch_id": target_batch,
                "expected_run_id": target_run, "actual_run_id": actual_run,
            })
            summary["target_selected"] = True
            return summary

    now = _now_iso()
    expected_status: str | None = None
    for row in rows:
        batch_id = str(row["batch_id"])
        if targeted and batch_id != target_batch:
            continue
        if targeted:
            summary["target_selected"] = True
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("batch payload 不是 JSON 对象")
            declared_batch = payload.get("batch_id")
            if declared_batch not in (None, "") and str(declared_batch) != batch_id:
                raise SyncConflict(
                    f"payload.batch_id={declared_batch!r} 与 eval_batches.batch_id={batch_id!r} 不一致",
                    conflicts=[{
                        "field": "batch_id", "existing": declared_batch, "incoming": batch_id,
                    }],
                )
            if targeted and target_run:
                actual_run = batch_runs.get(batch_id)
                if actual_run is None:
                    summary["errors"] += 1
                    summary["errors_detail"].append({
                        "kind": "run_link_missing", "batch_id": batch_id,
                        "expected_run_id": target_run,
                    })
                    continue
                if actual_run != target_run:
                    raise SyncConflict(
                        f"来源 RUN 与账本锁定不一致：expected={target_run!r} actual={actual_run!r}",
                        conflicts=[{
                            "field": "report_store.run_id", "existing": actual_run,
                            "incoming": target_run,
                        }],
                    )
            if targeted:
                expected_status = str(payload.get("status") or "completed")
            with connection:
                stats = _sync_batch(
                    connection, batch_id, payload, now, context=context,
                )
            for key in ("runs", "skipped", "metrics", "datasets"):
                summary[key] += int(stats[key])
        except SyncConflict as exc:
            connection.rollback()
            summary["errors"] += 1
            summary["conflicts"] += 1
            detail = {
                "kind": "conflict", "batch_id": batch_id,
                "message": str(exc), "conflicts": exc.conflicts,
            }
            summary["errors_detail"].append(detail)
            summary["conflicts_detail"].extend(
                [{"batch_id": batch_id, **item} for item in exc.conflicts]
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must survive a bad batch
            connection.rollback()
            summary["errors"] += 1
            summary["errors_detail"].append({
                "kind": "exception", "batch_id": batch_id,
                "error": f"{type(exc).__name__}: {exc}"[:500],
            })

    if targeted:
        verification = verify_management_projection(
            connection, target_batch, context, expected_status=expected_status,
        )
        summary["target_synced"] = bool(verification["target_synced"])
        summary["target_consistent"] = bool(verification["consistent"])
        summary["target_run_db_id"] = verification["run_db_id"]
        summary["target_issues"] = verification["issues"]
        if (
            summary["target_selected"] and not verification["consistent"]
            and summary["errors"] == 0
        ):
            summary["errors"] += 1
            summary["errors_detail"].append({
                "kind": "projection_not_consistent",
                "batch_id": target_batch, "issues": verification["issues"],
            })

    reports_ready = (not targeted) or (
        summary["target_synced"] and summary["errors"] == 0
    )
    if targeted and not reports_ready:
        # Never create an orphan report whose target RUN failed to project;
        # the retry after repair will insert the report and link run_id.
        summary["reports_deferred"] = len(report_rows)
    for row in (report_rows if reports_ready else []):
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("report payload 不是 JSON 对象")
            if targeted:
                linked = _report_targets_batch(payload, target_batch)
                if linked is not True:
                    summary["reports_out_of_scope"] += 1
                    continue
            with connection:
                inserted = _sync_report(
                    connection, str(row["id"]), str(row["created"]), payload, now
                )
            summary["reports" if inserted else "reports_skipped"] += 1
        except Exception as exc:  # noqa: BLE001 - report failure is reported separately
            connection.rollback()
            summary["report_errors"] += 1
            summary["report_errors_detail"].append({
                "report_id": str(row["id"]),
                "error": f"{type(exc).__name__}: {exc}"[:500],
            })

    if targeted:
        if summary["target_synced"] and summary["errors"] == 0 and summary["report_errors"] == 0:
            summary["state"] = "complete"
            summary["ok"] = True
        elif summary["target_synced"]:
            summary["state"] = "partial"
            summary["ok"] = False
        else:
            summary["state"] = "failed"
            summary["ok"] = False
    else:
        summary["state"] = (
            "complete" if summary["errors"] == 0 and summary["report_errors"] == 0
            else ("partial" if summary["runs"] or summary["reports"] else "failed")
        )
        summary["ok"] = summary["state"] == "complete"
    return summary


__all__ = [
    "SYNC_RUN_REQUEST_PREFIX", "SyncConflict", "sync_latest_runs",
    "verify_management_projection",
]
