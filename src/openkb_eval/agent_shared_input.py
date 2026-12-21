"""Write our evaluation batches directly into EvalAgent's shared v1.3 input.

This module is outside the Agent package. It consumes the immutable
``eval_batches`` records produced by the latest evaluator and emits the
existing shared SQLite contract read by
``openkb_eval.evolve.shared_input.load_shared_batch``. No Agent model, stage
or rule code is changed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).with_name("agent_shared_schema.sql")
DEFAULT_SHARED_INPUT = "eval/agent_input/shared_v13.sqlite3"
# Existing EvalAgent shared target rows (e.g. recall_in_domain >= 0.9) are effective from this date.
TARGET_EFFECTIVE_FROM = "2026-01-01T00:00:00Z"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def default_shared_input_path(
    report_store_path: str | Path,
    *,
    root: str | Path | None = None,
) -> Path:
    """Return the shared DB path; ``OPENKB_EVAL_AGENT_SHARED_DB`` overrides it."""
    override = os.environ.get("OPENKB_EVAL_AGENT_SHARED_DB", "").strip()
    if override:
        return Path(override)
    store = Path(report_store_path).resolve()
    project_root = Path(root).resolve() if root is not None else store.parent.parent
    return project_root / DEFAULT_SHARED_INPUT


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _ensure_schema(db: sqlite3.Connection) -> None:
    if _table_exists(db, "run") and _table_exists(db, "run_metric"):
        return
    db.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _dataset_files(root: Path) -> list[Path]:
    base = root / "eval" / "datasets"
    if not base.is_dir():
        return []
    return sorted(
        path
        for path in base.glob("*/*.jsonl")
        if path.name in {"qa.jsonl", "cases.jsonl"}
    )


def _fingerprint_index(root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return version-prefix -> full sha256 and full sha -> dataset file."""
    by_prefix: dict[str, str] = {}
    by_sha: dict[str, Path] = {}
    for path in _dataset_files(root):
        full = _sha256(path)
        by_prefix[full[:16]] = full
        by_sha[full] = path
    return by_prefix, by_sha


def _dataset_total_cases(path: Path | None, dataset_code: str) -> int:
    if path is None:
        return 0
    count = 0
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if row.get("dataset_id") in (None, dataset_code):
                    count += 1
    except (OSError, ValueError):
        return 0
    return count


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _as_float(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and value == value else None


def _as_int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _insert_system(db: sqlite3.Connection, code: str, now: str) -> int:
    row = db.execute("SELECT id FROM system WHERE system_code=?", (code,)).fetchone()
    if row:
        return int(row[0])
    column = db.execute(
        "SELECT COALESCE(MAX(id), 0) + 1 FROM system"
    ).fetchone()[0]
    db.execute(
        "INSERT INTO system(id, system_code, name, description, status, operator, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (column, code, code[:64] or "unknown", "OpenKB-Eval latest report store",
         "active", "operator", now, now),
    )
    return int(column)


def _insert_adapter(
    db: sqlite3.Connection,
    *,
    adapter_code: str,
    system_id: int,
    payload: Mapping[str, Any],
    now: str,
) -> int:
    row = db.execute(
        "SELECT id FROM adapter WHERE adapter_code=?", (adapter_code,)
    ).fetchone()
    if row:
        return int(row[0])
    capability = payload.get("capability")
    capability = capability if isinstance(capability, Mapping) else {}
    mode = str(capability.get("mode") or "blackbox")
    if mode not in {"blackbox", "greybox", "whitebox"}:
        mode = "blackbox"
    probes = capability.get("probes")
    probes = probes if isinstance(probes, list) else []
    new_id = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM adapter").fetchone()[0]
    db.execute(
        "INSERT INTO adapter("
        "id, adapter_code, system_id, name, mode, version, endpoint, token_configured, "
        "probes_available, capability_manifest, negotiation_status, status, operator, "
        "created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new_id, adapter_code, system_id, adapter_code, mode,
            str(capability.get("probe_version") or "unknown"),
            str((payload.get("scope") or {}).get("endpoint") or ""),
            0, _json(probes), _json(capability),
            "done" if capability else "pending", "active", "operator", now, now,
        ),
    )
    return int(new_id)


def _insert_dataset(
    db: sqlite3.Connection,
    *,
    code: str,
    version: str,
    track: str,
    total_cases: int,
    now: str,
) -> int:
    row = db.execute(
        "SELECT id FROM dataset WHERE dataset_code=? AND version=?", (code, version)
    ).fetchone()
    if row:
        return int(row[0])
    dimension = "security" if code.upper().startswith("SEC") else "quality"
    group = "security" if dimension == "security" else (
        "retrieval_qa" if code.upper().startswith("QA") else "quality"
    )
    current = db.execute(
        "SELECT 1 FROM dataset WHERE dataset_code=? AND is_current=1", (code,)
    ).fetchone() is None
    new_id = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM dataset").fetchone()[0]
    db.execute(
        "INSERT INTO dataset("
        "id, dataset_code, version, name, dimension, track, group_name, total_cases, "
        "annotated_cases, pending_cases, leak_check_hits, deleted_cases, version_locked, "
        "is_current, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new_id, code, version, code[:64] or code, dimension,
            track if track in {"PUBLIC", "PRIVATE"} else "PUBLIC", group,
            max(total_cases, 0), 0, 0, 0, 0, 0, 1 if current else 0, now, now,
        ),
    )
    return int(new_id)


def _corpus_fingerprint(payload: Mapping[str, Any], *, root: Path | None = None) -> str | None:
    evidence = payload.get("evidence")
    if isinstance(evidence, list):
        for entry in evidence:
            if not isinstance(entry, Mapping):
                continue
            metadata = entry.get("metadata")
            if not isinstance(metadata, Mapping):
                continue
            response = metadata.get("response")
            if not isinstance(response, Mapping):
                continue
            stats = response.get("corpus_stats")
            if not isinstance(stats, Mapping):
                continue
            value = stats.get("versionHash")
            if isinstance(value, str) and value.strip():
                return value
    # Some formal runners persist only per-question probe evidence and not the
    # audit response.  The shared input DB still needs a verifiable corpus
    # binding, so derive it from the actual local corpus file (never fabricate).
    if root is not None:
        scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
        target = str(scope.get("tested_system") or "").strip()
        candidates = []
        if target:
            candidates.append(Path(root) / "kb" / target / "chunks.jsonl")
        candidates.extend(sorted((Path(root) / "kb").glob("*/chunks.jsonl")))
        for candidate in candidates:
            if candidate.is_file():
                return _sha256(candidate)
    return None


def _quality_scope(
    item: Mapping[str, Any],
    *,
    corpus_fp: str | None,
    version_fp: dict[str, str],
    dataset_fp: dict[str, str],
) -> dict[str, Any]:
    scope = copy.deepcopy(dict(item))
    provenance = copy.deepcopy(scope.get("provenance") or {})
    if not isinstance(provenance, dict):
        provenance = {}
    raw_datasets = scope.get("datasets") or []
    versions = provenance.get("dataset_versions")
    versions = dict(versions) if isinstance(versions, Mapping) else {}
    fingerprints: dict[str, dict[str, str | None]] = {}
    for entry in raw_datasets:
        if not isinstance(entry, Mapping):
            continue
        code = entry.get("dataset_id")
        if not isinstance(code, str) or not code:
            continue
        version = versions.get(code) or entry.get("version")
        if isinstance(version, str) and version:
            versions[code] = version
        fingerprints[code] = {
            "corpus": corpus_fp,
            "dataset": (
                version_fp.get(version) if isinstance(version, str) else None
            ) or dataset_fp.get(code) or version,
        }
    provenance["dataset_versions"] = versions
    provenance["fingerprints"] = fingerprints
    scope["provenance"] = provenance
    scope.setdefault("question_source", "UNCLASSIFIED")
    if not scope.get("question_source"):
        scope["question_source"] = "UNCLASSIFIED"
    if not scope.get("track"):
        scope["track"] = "PUBLIC"
    if not scope.get("metric_run_id"):
        codes = sorted(str(e.get("dataset_id")) for e in raw_datasets
                       if isinstance(e, Mapping) and e.get("dataset_id"))
        scope["metric_run_id"] = f"{scope.get('metric_id') or 'metric'}:{'+'.join(codes) or 'UNKNOWN'}"
    return scope


def _status_light(result: Mapping[str, Any]) -> tuple[str, str | None, str | None]:
    """Map latest evaluator status to the v1.3 status_light column."""
    raw = str(result.get("status") or "")
    reason = result.get("reason")
    reason = reason if isinstance(reason, str) and reason.strip() else None
    if raw in {"green", "yellow", "red", "trend"}:
        return raw, None, reason
    if raw == "observation":
        return "trend", None, reason
    return "na", reason or "上游结果不可测", None


def _insert_evidence(
    db: sqlite3.Connection,
    *,
    payload: Mapping[str, Any],
    run_id: int,
    now: str,
) -> int:
    inserted = 0
    entries = payload.get("evidence")
    if not isinstance(entries, list):
        return 0
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        code = entry.get("evidence_id")
        if not isinstance(code, str) or not code:
            continue
        exists = db.execute(
            "SELECT 1 FROM evidence WHERE evidence_code=?", (code,)
        ).fetchone()
        if exists:
            continue
        probe = entry.get("probe")
        evidence_type = "timing" if probe in {"query", "retrieve", "audit"} else "metric"
        detail = entry.get("metadata")
        if detail is None:
            detail = entry
        db.execute(
            "INSERT INTO evidence("
            "evidence_code, evidence_type, title, detail, payload_ref, payload_digest, "
            "related_run_id, created_at"
            ") VALUES (?,?,?,?,?,?,?,?)",
            (
                code, evidence_type, str(probe or "evidence"),
                json.dumps(detail, ensure_ascii=False, default=str),
                None, entry.get("payload_digest"), run_id, now,
            ),
        )
        inserted += 1
    return inserted


def _insert_run(
    db: sqlite3.Connection,
    *,
    batch: Mapping[str, Any],
    root: Path,
    version_fp: dict[str, str],
    dataset_fp: dict[str, Path],
    now: str,
) -> dict[str, int] | None:
    batch_id = batch.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        return None
    if db.execute("SELECT 1 FROM run WHERE run_code=?", (batch_id,)).fetchone():
        return None
    scope = batch.get("scope") if isinstance(batch.get("scope"), Mapping) else {}
    results = batch.get("results")
    results = [r for r in results if isinstance(r, Mapping)] if isinstance(results, list) else []
    if not results:
        return None
    tested_system = str(scope.get("tested_system") or "unknown")
    adapter_code = str(scope.get("adapter_id") or "unknown-adapter")
    system_id = _insert_system(db, tested_system, now)
    adapter_id = _insert_adapter(
        db, adapter_code=adapter_code, system_id=system_id, payload=batch, now=now,
    )
    first = results[0]
    provenance = first.get("provenance") if isinstance(first.get("provenance"), Mapping) else {}
    level = str(provenance.get("trigger_level") or "T0")
    if level not in {"T0", "T1", "T2", "T3"}:
        level = "T0"
    status = str(batch.get("status") or "completed")
    if status not in {"queued", "running", "paused", "completed", "failed", "partial"}:
        status = "completed"
    started_at = batch.get("started_at") if isinstance(batch.get("started_at"), str) else now
    finished_at = batch.get("finished_at") if isinstance(batch.get("finished_at"), str) else now

    # Gather dataset versions and rows from every result in this batch.
    dataset_versions: dict[str, str] = {}
    selected_counts: dict[str, int] = defaultdict(int)
    for result in results:
        prov = result.get("provenance") if isinstance(result.get("provenance"), Mapping) else {}
        declared = prov.get("dataset_versions") if isinstance(prov.get("dataset_versions"), Mapping) else {}
        for entry in result.get("datasets") or []:
            if not isinstance(entry, Mapping):
                continue
            code = entry.get("dataset_id")
            if not isinstance(code, str) or not code:
                continue
            version = entry.get("version") or declared.get(code) or "UNVERIFIED"
            dataset_versions[str(code)] = str(version)
            selected_counts[str(code)] = max(
                selected_counts[str(code)], _as_int(entry.get("selected_count")),
            )
    run_id = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM run").fetchone()[0]
    db.execute(
        "INSERT INTO run("
        "id, run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, level, "
        "trigger_mode, status, report_format, progress, metric_total, metric_done, "
        "llm_call_count, llm_call_limit, started_at, finished_at, operator, created_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id, batch_id, adapter_id, adapter_code, adapter_code, level,
            "manual", status, "markdown", 1.0, len({str(r.get("metric_id") or "") for r in results}),
            len({str(r.get("metric_id") or "") for r in results}), 0, 0,
            started_at, finished_at, "operator", started_at,
        ),
    )
    # dataset rows + run_dataset bridge
    dataset_ids: dict[tuple[str, str], int] = {}
    datasets_added = 0
    for code, version in sorted(dataset_versions.items()):
        full = version_fp.get(version)
        path = dataset_fp.get(full) if full else None
        total = _dataset_total_cases(path, code) or max(selected_counts[code], 1)
        dataset_id = _insert_dataset(
            db, code=code, version=version, track=str(first.get("track") or "PUBLIC"),
            total_cases=total, now=now,
        )
        dataset_ids[(code, version)] = dataset_id
        exists = db.execute(
            "SELECT 1 FROM run_dataset WHERE run_id=? AND dataset_id=?", (run_id, dataset_id)
        ).fetchone()
        if not exists:
            done = min(max(selected_counts[code], 1), total)
            db.execute(
                "INSERT INTO run_dataset("
                "run_id, dataset_id, dataset_code, dataset_version, case_total, case_done, status"
                ") VALUES (?,?,?,?,?,?,?)",
                (run_id, dataset_id, code, version, total, done,
                 "completed" if status == "completed" else "running"),
            )
            datasets_added += 1

    corpus_fp = _corpus_fingerprint(batch, root=root)
    evidence_added = _insert_evidence(db, payload=batch, run_id=run_id, now=now)
    by_metric: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for result in results:
        code = result.get("metric_id")
        if isinstance(code, str) and code:
            by_metric[code].append(result)

    metrics_added = 0
    for metric_code, items in by_metric.items():
        scopes = [
            _quality_scope(
                item,
                corpus_fp=corpus_fp,
                version_fp=version_fp,
                dataset_fp={key: str(value) for key, value in dataset_fp.items()},
            )
            for item in items
        ]
        first_item = items[0]
        light, na_reason, light_reason = _status_light(first_item)
        ci = first_item.get("confidence_interval")
        ci = ci if isinstance(ci, Mapping) else {}
        sample = first_item.get("sample")
        sample = sample if isinstance(sample, Mapping) else {}
        provenance = first_item.get("provenance")
        provenance = provenance if isinstance(provenance, Mapping) else {}
        target = first_item.get("target")
        target = target if isinstance(target, Mapping) else {}
        caliber = {
            "schema": "openkb-eval->agent-shared-v1.3",
            "task_id": scope.get("task_id") or "openkb-eval",
            "diagnostic_id": first_item.get("diagnostic_id"),
            "scopes": scopes,
        }
        existing_metric = db.execute(
            "SELECT 1 FROM run_metric WHERE run_id=? AND metric_code=?",
            (run_id, metric_code),
        ).fetchone()
        if existing_metric:
            continue
        db.execute(
            "INSERT INTO run_metric("
            "run_id, metric_code, value, value_unit, ci_lower, ci_upper, ci_level, "
            "sample_size, failed_count, target_value, delta_value, status_light, "
            "light_reason, na_reason, caliber_json, judge_calls, computed_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, metric_code,
                _as_float(first_item.get("value")),
                first_item.get("unit") if first_item.get("unit") in {"ratio", "count", "ms"} else "ratio",
                _as_float(ci.get("lower")), _as_float(ci.get("upper")),
                _as_float(ci.get("level")) or 0.95,
                _as_int(sample.get("valid_count")),
                _as_int(sample.get("excluded_count")),
                _as_float(target.get("value")),
                None, light, light_reason, na_reason,
                _json(caliber), _as_int(first_item.get("judge_calls")),
                first_item.get("computed_at") or finished_at,
            ),
        )
        metrics_added += 1
        # Optional target line: only publish when the evaluator actually supplied one.
        if target and _as_float(target.get("value")) is not None:
            value = _as_float(target.get("value"))
            operator = str(target.get("operator") or target.get("relation") or "at_least")
            relation = {"at_least": "gte", "at_most": "lte", "equal": "eq",
                        "gte": "gte", "lte": "lte", "eq": "eq"}.get(operator, "gte")
            exists_target = db.execute(
                "SELECT 1 FROM metric_target WHERE metric_code=? AND system_id=? "
                "AND target_value=? AND target_relation=? AND effective_to IS NULL",
                (metric_code, system_id, value, relation),
            ).fetchone()
            if not exists_target:
                new_target = db.execute(
                    "SELECT COALESCE(MAX(id), 0) + 1 FROM metric_target"
                ).fetchone()[0]
                db.execute(
                    "INSERT INTO metric_target("
                    "id, metric_code, system_id, target_value, target_relation, tolerance_pp, "
                    "effective_from"
                    ") VALUES (?,?,?,?,?,?,?)",
                    (new_target, metric_code, system_id, value, relation,
                     _as_float(target.get("tolerance_pp")) or 0.05, TARGET_EFFECTIVE_FROM),
                )
    return {
        "run": 1, "metrics": metrics_added, "datasets": datasets_added,
        "evidence": evidence_added,
    }


def sync_report_store_to_agent_shared(
    report_store_path: str | Path,
    shared_path: str | Path | None = None,
    *,
    root: str | Path | None = None,
    batch_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Emit report-store batches into a shared v1.3 DB (idempotent)."""
    store_path = Path(report_store_path).resolve()
    project_root = Path(root).resolve() if root is not None else store_path.parent.parent
    target = (
        Path(shared_path).resolve()
        if shared_path is not None
        else default_shared_input_path(store_path, root=project_root).resolve()
    )
    if target == store_path:
        raise ValueError("report_store 与 Agent shared 输入必须是不同文件")
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store_path)) as source:
        source.row_factory = sqlite3.Row
        if batch_ids is None:
            rows = list(source.execute("SELECT batch_id, payload FROM eval_batches ORDER BY rowid"))
        else:
            ids = [str(item) for item in batch_ids if item]
            ids = list(dict.fromkeys(ids))
            rows = []
            for batch_id in ids:
                row = source.execute(
                    "SELECT batch_id, payload FROM eval_batches WHERE batch_id=?", (batch_id,)
                ).fetchone()
                if row:
                    rows.append(row)
    version_fp, dataset_fp = _fingerprint_index(project_root)
    summary = {
        "runs": 0, "skipped": 0, "metrics": 0, "datasets": 0, "evidence": 0,
        "shared_path": str(target), "anchor_run_code": None,
    }
    if not rows:
        return summary
    with closing(sqlite3.connect(target)) as db:
        _ensure_schema(db)
        with db:
            for row in rows:
                batch = json.loads(row["payload"])
                if not isinstance(batch, Mapping):
                    summary["skipped"] += 1
                    continue
                result = _insert_run(
                    db, batch=batch, root=project_root,
                    version_fp=version_fp, dataset_fp=dataset_fp, now=_now(),
                )
                if result is None:
                    summary["skipped"] += 1
                    continue
                summary["runs"] += 1
                summary["metrics"] += result["metrics"]
                summary["datasets"] += result["datasets"]
                summary["evidence"] += result["evidence"]
                summary["anchor_run_code"] = str(batch.get("batch_id") or "")
    return summary


__all__ = [
    "DEFAULT_SHARED_INPUT",
    "SCHEMA_PATH",
    "default_shared_input_path",
    "sync_report_store_to_agent_shared",
]
