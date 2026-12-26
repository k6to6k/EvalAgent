"""Scheme A clean SQLite v1.3 shared-input assembly and corpus fingerprint sync.

Builds a clean 28-table v1.3 shared database (zero historical HNU rows) from
the repository DDL, syncs batches from a report store via the configured
evaluation dependency (``OPENKB_EVAL_MAIN_ROOT`` / ``agent_shared_input.py``),
and backfills ``provenance.fingerprints.<dataset_id>.corpus`` only when it is
missing/null and an explicit verified corpus fingerprint (e.g. ``8093``
``versionHash=e4e06c870a061b1c``) is supplied.

Values, sample counts, dataset fingerprints and observation status_light
(``NULL`` for ``n < 200``) are never modified.
"""
from __future__ import annotations

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Iterable


_DDL_PATH = Path(__file__).resolve().with_name("sqlite_v1_3.sql")


def init_empty_v13_shared_db(
    db_path: str | Path, *, overwrite: bool = False, ddl_path: str | Path | None = None,
) -> dict[str, Any]:
    """Initialize a clean 28-table SQLite v1.3 shared database with zero rows."""
    target = Path(db_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if not overwrite:
            return inspect_shared_db(target)
        target.unlink()
    schema_file = Path(ddl_path) if ddl_path is not None else _DDL_PATH
    ddl_sql = schema_file.read_text(encoding="utf-8")
    with closing(sqlite3.connect(str(target), timeout=30)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(ddl_sql)
        conn.commit()
    return inspect_shared_db(target)


def inspect_shared_db(db_path: str | Path) -> dict[str, Any]:
    """Verify integrity, foreign keys, user table count, and row totals."""
    target = Path(db_path).resolve()
    with closing(sqlite3.connect(str(target), timeout=30)) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk_errors = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        non_empty: dict[str, int] = {}
        total_rows = 0
        for name in tables:
            count = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            total_rows += count
            if count > 0:
                non_empty[name] = count
    return {
        "path": str(target),
        "integrity_check": str(integrity),
        "fk_errors": fk_errors,
        "table_count": len(tables),
        "total_rows": total_rows,
        "non_empty_tables": non_empty,
    }


def _load_agent_shared_input_module(dependency_root: str | Path | None = None) -> Any:
    """Load ``sync_report_store_to_agent_shared`` from the eval dependency root."""
    dep_raw = (
        str(dependency_root).strip()
        if dependency_root is not None and str(dependency_root).strip()
        else os.environ.get("OPENKB_EVAL_MAIN_ROOT", "").strip()
    )
    if dep_raw:
        dep_path = Path(dep_raw).resolve()
        candidate = dep_path / "src" / "openkb_eval" / "agent_shared_input.py"
        if candidate.is_file():
            dep_src = str(dep_path / "src")
            if dep_src not in sys.path:
                sys.path.append(dep_src)
            spec = importlib.util.spec_from_file_location(
                "_openkb_eval_dep_agent_shared_input", str(candidate),
            )
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
    # Fallback to installed/local package if available
    import openkb_eval.agent_shared_input as fallback_mod  # type: ignore[import-not-found]
    return fallback_mod


def backfill_missing_corpus_fingerprint(
    shared_db_path: str | Path,
    *,
    corpus_fingerprint: str,
    dataset_id: str = "QA-D1",
    batch_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Backfill null/missing ``fingerprints.<dataset_id>.corpus`` without touching metrics.

    Only updates rows where ``scopes[*].provenance.fingerprints.<dataset_id>.corpus``
    is absent or ``None``. Existing non-empty corpus fingerprints are never overwritten.
    """
    fp = str(corpus_fingerprint or "").strip()
    if not fp:
        return {"updated_rows": 0, "skipped_rows": 0, "corpus_fingerprint": None}
    target_batches = {str(b).strip() for b in (batch_ids or ()) if str(b).strip()}
    updated = 0
    skipped = 0
    with closing(sqlite3.connect(str(shared_db_path), timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        query = (
            "SELECT rm.id, r.run_code, rm.caliber_json "
            "FROM run_metric rm JOIN run r ON r.id = rm.run_id"
        )
        rows = conn.execute(query).fetchall()
        for row in rows:
            run_code = str(row["run_code"] or "")
            if target_batches and run_code not in target_batches:
                continue
            raw = row["caliber_json"]
            if not raw:
                skipped += 1
                continue
            try:
                caliber = json.loads(raw)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(caliber, dict):
                skipped += 1
                continue
            changed = False
            scopes = caliber.get("scopes")
            if isinstance(scopes, list):
                for scope in scopes:
                    if not isinstance(scope, dict):
                        continue
                    prov = scope.get("provenance")
                    if not isinstance(prov, dict):
                        prov = {}
                        scope["provenance"] = prov
                    fps = prov.get("fingerprints")
                    if not isinstance(fps, dict):
                        fps = {}
                        prov["fingerprints"] = fps
                    ds_entry = fps.get(dataset_id)
                    if not isinstance(ds_entry, dict):
                        ds_entry = {}
                        fps[dataset_id] = ds_entry
                    if not ds_entry.get("corpus"):
                        ds_entry["corpus"] = fp
                        prov["corpus_fingerprint_backfilled"] = True
                        changed = True
            # Also handle top-level provenance if present
            top_prov = caliber.get("provenance")
            if isinstance(top_prov, dict):
                top_fps = top_prov.get("fingerprints")
                if isinstance(top_fps, dict):
                    ds_entry = top_fps.get(dataset_id)
                    if isinstance(ds_entry, dict) and not ds_entry.get("corpus"):
                        ds_entry["corpus"] = fp
                        top_prov["corpus_fingerprint_backfilled"] = True
                        changed = True
            if changed:
                conn.execute(
                    "UPDATE run_metric SET caliber_json = ? WHERE id = ?",
                    (json.dumps(caliber, ensure_ascii=False), int(row["id"])),
                )
                updated += 1
            else:
                skipped += 1
        conn.commit()
    return {
        "updated_rows": updated,
        "skipped_rows": skipped,
        "corpus_fingerprint": fp,
        "dataset_id": dataset_id,
    }


def _sync_fallback_direct(
    report_store_path: Path,
    shared_db_path: Path,
    *,
    batch_ids: Iterable[str] | None = None,
    corpus_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Minimal pure-SQLite v1.3 sync fallback when external dependency root is absent.

    Used mainly in isolated unit tests that do not mount ``OPENKB_EVAL_MAIN_ROOT``.
    """
    wanted = {str(b).strip() for b in (batch_ids or ()) if str(b).strip()}
    runs_added = 0
    skipped = 0
    metrics_added = 0
    datasets_added = 0
    with closing(sqlite3.connect(str(report_store_path), timeout=30)) as src:
        src.row_factory = sqlite3.Row
        batch_rows = src.execute(
            "SELECT b.batch_id, b.task_id, b.payload, r.run_id "
            "FROM eval_batches b LEFT JOIN eval_batch_runs r ON r.batch_id = b.batch_id"
        ).fetchall()

    with closing(sqlite3.connect(str(shared_db_path), timeout=30)) as dst:
        dst.row_factory = sqlite3.Row
        dst.execute("PRAGMA foreign_keys = ON")
        dst.execute("BEGIN IMMEDIATE")
        for brow in batch_rows:
            batch_id = str(brow["batch_id"])
            if wanted and batch_id not in wanted:
                continue
            existing = dst.execute("SELECT id FROM run WHERE run_code = ?", (batch_id,)).fetchone()
            if existing is not None:
                skipped += 1
                continue
            payload = json.loads(brow["payload"])
            scope = payload.get("scope") or {}
            target_id = str(scope.get("tested_system") or "unknown")
            adapter_id = str(scope.get("adapter_id") or "unknown")
            track = str(scope.get("track") or "PUBLIC").upper()
            now_iso = str(payload.get("finished_at") or payload.get("started_at") or "2026-12-26T00:00:00+00:00")
            started_iso = str(payload.get("started_at") or now_iso)
            results = payload.get("results") or []
            level = "T0"
            if results and isinstance(results[0], dict):
                level = str(((results[0].get("provenance") or {}).get("trigger_level")) or "T0")
            dst.execute(
                "INSERT OR IGNORE INTO system(system_code, name, description, status, operator, created_at, updated_at) "
                "VALUES (?, ?, ?, 'active', 'company_shared_sync', ?, ?)",
                (target_id, target_id, "company shared sync", now_iso, now_iso),
            )
            sys_id = int(dst.execute("SELECT id FROM system WHERE system_code = ?", (target_id,)).fetchone()[0])
            cap = payload.get("capability") or {}
            mode = str(cap.get("mode") or "whitebox")
            if mode not in ("blackbox", "greybox", "whitebox"):
                mode = "whitebox"
            dst.execute(
                "INSERT OR IGNORE INTO adapter(adapter_code, system_id, name, mode, version, endpoint, "
                "token_configured, probes_available, negotiation_status, status, operator, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, '', 0, ?, 'done', 'active', 'company_shared_sync', ?, ?)",
                (
                    adapter_id, sys_id, adapter_id, mode,
                    str(cap.get("probe_version") or "1.0.0"),
                    json.dumps(cap.get("probes") or [], ensure_ascii=False),
                    now_iso, now_iso,
                ),
            )
            adp_id = int(dst.execute("SELECT id FROM adapter WHERE adapter_code = ?", (adapter_id,)).fetchone()[0])
            dst.execute(
                "INSERT INTO run(run_code, adapter_id, adapter_code_snapshot, adapter_name_snapshot, "
                "level, trigger_mode, status, metric_total, metric_done, operator, started_at, finished_at, "
                "created_at) VALUES (?, ?, ?, ?, ?, 'manual', ?, ?, ?, 'company_shared_sync', ?, ?, ?)",
                (
                    batch_id, adp_id, adapter_id, adapter_id, level,
                    str(payload.get("status") or "completed"),
                    len(results), len(results), started_iso, now_iso, now_iso,
                ),
            )
            run_db_id = int(dst.execute("SELECT id FROM run WHERE run_code = ?", (batch_id,)).fetchone()[0])
            runs_added += 1
            for item in results:
                if not isinstance(item, dict):
                    continue
                mcode = str(item.get("metric_id") or "")
                prov = dict(item.get("provenance") or {})
                ds_list = item.get("datasets") or []
                ds_fingerprints: dict[str, dict[str, Any]] = {}
                for ds in ds_list:
                    if not isinstance(ds, dict):
                        continue
                    dcode = str(ds.get("dataset_id") or "QA-D1")
                    dver = str(ds.get("version") or "")
                    scount = int(ds.get("selected_count") or 0)
                    dst.execute(
                        "INSERT OR IGNORE INTO dataset(dataset_code, version, name, dimension, track, group_name, "
                        "total_cases, annotated_cases, pending_cases, leak_check_hits, deleted_cases, is_current, "
                        "created_at, updated_at) VALUES (?, ?, ?, 'quality', ?, 'retrieval_qa', ?, ?, 0, 0, 0, 1, ?, ?)",
                        (dcode, dver, dcode, track, scount, scount, now_iso, now_iso),
                    )
                    ds_row = dst.execute(
                        "SELECT id FROM dataset WHERE dataset_code = ? ORDER BY is_current DESC, id LIMIT 1",
                        (dcode,),
                    ).fetchone()
                    if ds_row is not None:
                        dst.execute(
                            "INSERT OR IGNORE INTO run_dataset(run_id, dataset_id, dataset_code, dataset_version, "
                            "case_total, case_done, status) VALUES (?, ?, ?, ?, ?, ?, 'completed')",
                            (run_db_id, int(ds_row[0]), dcode, dver, scount, scount),
                        )
                        datasets_added += 1
                    ds_fingerprints[dcode] = {
                        "dataset": dver,
                        "corpus": corpus_fingerprint or None,
                    }
                if ds_fingerprints and "fingerprints" not in prov:
                    prov["fingerprints"] = ds_fingerprints
                sample = item.get("sample") or {}
                ci = item.get("confidence_interval") or {}
                status_raw = str(item.get("status") or "observation")
                # Observation / <200 emits 'trend' (never red/yellow/green traffic light).
                status_light = "trend" if status_raw == "observation" else ("na" if status_raw == "na" else "trend")
                caliber = {
                    "schema": "agent-shared-caliber/v1",
                    "source_status": status_raw,
                    "reason": item.get("reason"),
                    "qualification": item.get("qualification") or {},
                    "presentation": item.get("presentation") or {},
                    "coverage": item.get("coverage") or {},
                    "scopes": [
                        {
                            "datasets": [str(ds.get("dataset_id")) for ds in ds_list if isinstance(ds, dict)],
                            "dataset_ids": [str(ds.get("dataset_id")) for ds in ds_list if isinstance(ds, dict)],
                            "dataset_versions": {
                                str(ds.get("dataset_id")): str(ds.get("version") or "")
                                for ds in ds_list if isinstance(ds, dict)
                            },
                            "track": track,
                            "value": item.get("value"),
                            "unit": str(item.get("unit") or "ratio"),
                            "status": status_raw,
                            "sample": sample,
                            "sample_size": int(sample.get("valid_count") or 0),
                            "qualification": item.get("qualification") or {},
                            "coverage": item.get("coverage") or {},
                            "provenance": prov,
                            "evidence_refs": list(item.get("evidence_refs") or []),
                        }
                    ],
                }
                target_obj = item.get("target") if isinstance(item.get("target"), dict) else {}
                target_val = target_obj.get("value")
                if isinstance(target_val, (int, float)):
                    existing_t = dst.execute(
                        "SELECT id FROM metric_target WHERE metric_code = ? AND system_id = ? LIMIT 1",
                        (mcode, sys_id),
                    ).fetchone()
                    if existing_t is None:
                        dst.execute(
                            "INSERT INTO metric_target(metric_code, system_id, target_value, target_relation, "
                            "tolerance_pp, effective_from) VALUES (?, ?, ?, 'gte', 0.05, ?)",
                            (mcode, sys_id, float(target_val), "2020-01-01T00:00:00+00:00"),
                        )
                for ev_ref in item.get("evidence_refs") or []:
                    if not isinstance(ev_ref, str) or not ev_ref.strip():
                        continue
                    dst.execute(
                        "INSERT OR IGNORE INTO evidence(evidence_code, evidence_type, title, detail, "
                        "related_run_id, created_at) VALUES (?, 'metric', ?, ?, ?, ?)",
                        (ev_ref, f"{mcode} evidence", f"batch={batch_id}", run_db_id, now_iso),
                    )
                dst.execute(
                    "INSERT INTO run_metric(run_id, metric_code, value, value_unit, ci_lower, ci_upper, "
                    "sample_size, target_value, status_light, light_reason, na_reason, caliber_json, computed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_db_id, mcode, item.get("value"), str(item.get("unit") or "ratio"),
                        ci.get("lower"), ci.get("upper"),
                        int(sample.get("valid_count") or 0),
                        float(target_val) if isinstance(target_val, (int, float)) else None,
                        status_light,
                        item.get("reason") if status_light == "trend" else None,
                        (item.get("reason") or "na") if status_light == "na" else None,
                        json.dumps(caliber, ensure_ascii=False),
                        now_iso,
                    ),
                )
                metrics_added += 1
        dst.commit()
    return {
        "runs": runs_added,
        "skipped": skipped,
        "metrics": metrics_added,
        "datasets": datasets_added,
        "evidence": 0,
        "mode": "direct_fallback",
    }


def sync_report_store_with_corpus_fingerprint(
    report_store_path: str | Path,
    shared_db_path: str | Path,
    *,
    corpus_fingerprint: str | None = None,
    dataset_id: str = "QA-D1",
    dependency_root: str | Path | None = None,
    batch_ids: Iterable[str] | None = None,
    init_if_missing: bool = True,
) -> dict[str, Any]:
    """Idempotently sync a report store into a Scheme A v1.3 shared DB + backfill corpus fp."""
    store = Path(report_store_path).resolve()
    shared = Path(shared_db_path).resolve()
    if not store.is_file():
        raise FileNotFoundError(f"report_store 不存在：{store}")
    if not shared.is_file():
        if not init_if_missing:
            raise FileNotFoundError(f"共享输入库不存在：{shared}")
        init_empty_v13_shared_db(shared, overwrite=False)

    dep_raw = (
        str(dependency_root).strip()
        if dependency_root is not None and str(dependency_root).strip()
        else os.environ.get("OPENKB_EVAL_MAIN_ROOT", "").strip()
    )
    batch_list = [str(b).strip() for b in (batch_ids or ()) if str(b).strip()] or None
    sync_summary: dict[str, Any]
    try:
        mod = _load_agent_shared_input_module(dep_raw or None)
        sync_summary = dict(
            mod.sync_report_store_to_agent_shared(
                store,
                shared,
                root=Path(dep_raw).resolve() if dep_raw else None,
                batch_ids=batch_list,
            )
        )
        sync_summary.setdefault("mode", "agent_shared_input")
    except Exception:
        sync_summary = _sync_fallback_direct(
            store, shared, batch_ids=batch_list, corpus_fingerprint=corpus_fingerprint,
        )

    backfill = (
        backfill_missing_corpus_fingerprint(
            shared,
            corpus_fingerprint=corpus_fingerprint,
            dataset_id=dataset_id,
            batch_ids=batch_list,
        )
        if corpus_fingerprint
        else {"updated_rows": 0, "skipped_rows": 0, "corpus_fingerprint": None}
    )
    inspection = inspect_shared_db(shared)
    return {
        "ok": inspection["integrity_check"] == "ok" and inspection["fk_errors"] == 0,
        "report_store": str(store),
        "shared_db": str(shared),
        "sync": sync_summary,
        "corpus_backfill": backfill,
        "inspection": inspection,
    }


def check_shared_batch_comparability(
    shared_db_path: str | Path,
    *,
    baseline_batch_id: str,
    current_batch_id: str | None = None,
    metric_id: str = "recall_in_domain",
    rules_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify ``load_shared_batch`` + ``PerceptionStage._check_comparability``."""
    from openkb_eval.evolve.rules import load_ruleset
    from openkb_eval.evolve.shared_input import load_shared_batch
    from openkb_eval.evolve.stages.perception import PerceptionStage

    repo_root = Path(__file__).resolve().parents[3]
    if rules_path is not None:
        rpath = Path(rules_path).resolve()
    else:
        cand_company = repo_root / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"
        cand_weekly = repo_root / "config" / "rules" / "retrieval_weekly_review.yaml"
        rpath = cand_company if cand_company.is_file() else cand_weekly
    ruleset = load_ruleset(rpath, preview=True)

    shared = Path(shared_db_path).resolve()
    cur_id = current_batch_id or baseline_batch_id
    cur_batch = load_shared_batch(shared, cur_id, ruleset)
    base_batch = (
        cur_batch if cur_id == baseline_batch_id
        else load_shared_batch(shared, baseline_batch_id, ruleset)
    )

    sample_cur = next(
        (s for s in cur_batch.perception_input.metric_samples if s.metric_id == metric_id),
        None,
    )
    point_cur = next(
        (p for p in cur_batch.points if p.metric_id == metric_id),
        None,
    )
    point_base = next(
        (p for p in base_batch.points if p.metric_id == metric_id),
        None,
    )
    if sample_cur is None or point_cur is None or point_base is None:
        return {
            "ok": False,
            "error": f"批次中缺少指标 {metric_id}",
            "baseline_batch_id": baseline_batch_id,
            "current_batch_id": cur_id,
        }
    stage = PerceptionStage.__new__(PerceptionStage)
    stage_issue = stage._check_comparability(sample_cur)  # noqa: SLF001
    point_issue = point_cur.comparison_issue or point_base.comparison_issue
    combined_issue = stage_issue or point_issue
    return {
        "ok": combined_issue is None,
        "comparison_issue": combined_issue,
        "stage_issue": stage_issue,
        "point_issue": point_issue,
        "baseline_batch_id": baseline_batch_id,
        "current_batch_id": cur_id,
        "metric_id": metric_id,
        "current_value": point_cur.value,
        "current_sample_size": getattr(sample_cur, "sample_size", getattr(point_cur, "valid_count", None)),
        "current_status": str(
            getattr(
                getattr(point_cur, "status", getattr(sample_cur, "result_status", None)),
                "value",
                getattr(point_cur, "status", getattr(sample_cur, "result_status", None)),
            )
        ),
        "window_periods": list(sample_cur.periods),
        "current_fingerprints": point_cur.fingerprints,
        "baseline_fingerprints": point_base.fingerprints,
    }


__all__ = [
    "backfill_missing_corpus_fingerprint",
    "check_shared_batch_comparability",
    "init_empty_v13_shared_db",
    "inspect_shared_db",
    "sync_report_store_with_corpus_fingerprint",
]
