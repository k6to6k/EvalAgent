"""Scheme A clean SQLite v1.3 shared-input assembly and corpus fingerprint sync.

Builds a clean 28-table v1.3 shared database (zero historical HNU rows) from
the repository DDL, syncs batches from a report store via the configured
evaluation dependency (``OPENKB_EVAL_MAIN_ROOT`` / ``agent_shared_input.py``),
and backfills ``provenance.fingerprints.<dataset_id>.corpus`` only when it is
missing/null and an explicit verified corpus fingerprint (e.g. ``8093``
``versionHash=e4e06c870a061b1c``) is supplied.

Values, sample counts, dataset fingerprints and observation status_light
(``'trend'`` for ``n < 200``, per v1.3 DDL ``NOT NULL`` constraint) are never modified.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from typing import Any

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
    mod = _load_agent_shared_input_module(dep_raw or None)
    sync_root = Path(dep_raw).resolve() if dep_raw else Path(__file__).resolve().parents[3]
    sync_summary = dict(
        mod.sync_report_store_to_agent_shared(
            store,
            shared,
            root=sync_root,
            batch_ids=batch_list,
        )
    )
    sync_summary.setdefault("mode", "agent_shared_input")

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
