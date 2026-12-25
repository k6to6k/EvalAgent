"""Read-only measurement lineage from real report batches to Perception.

This module joins the tool package's real evidence to the existing B-side
Perception entry points without copying or recomputing any score:

    report_store.db (eval_batches / eval_batch_runs / embedded evidence)
        -> shared_v13.sqlite3 (run / run_dataset / run_metric / evidence)
        -> shared_input.load_shared_batch -> shared_review.review (preview)
        -> anchor_qualification + fastgpt_comparability (formal gate)
        -> shared_review.perceive (deployment-shaped entry; refusal only)

The probe never persists Incidents, never writes either database and never
changes thresholds, targets, capability or historical records.  A rule preview
match is labelled separately from a formally eligible Incident: for the current
FastGPT batches the preview matches target-line rules, while the formal gate
rejects the input as incomparable, so ``incident`` is ``None``.

The output is a plain JSON-serialisable mapping (schema
``openkb-eval->measurement-lineage-v1``) intended for A-side consumption and
for audit evidence.  A separate CLI lives in
``scripts/perception_real_data_probe.py``.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from openkb_eval.evolve.anchor_qualification import AnchorAssessment, assess_formal_anchor
from openkb_eval.evolve.fastgpt_comparability import (
    EXPECTED_SNAPSHOT,
    PERIOD_SNAPSHOTS,
    ComparabilityReport,
    assess_fastgpt_run,
    formal_fastgpt_gate,
)
from openkb_eval.evolve.rules import RuleSet, load_ruleset
from openkb_eval.evolve.shared_input import SharedBatch, SharedPoint, load_shared_batch
from openkb_eval.evolve.shared_review import perceive, review
from openkb_eval.evolve.target_version_provenance import VersionSourceAudit, audit_retest_config

SCHEMA = "openkb-eval->measurement-lineage-v1"
PROBE_SCHEMA = "openkb-eval->perception-real-data-probe-v1"
TARGET_BATCHES = (
    "e5bc16dffc724ff7930a2324bbb1a8c6",  # RUN-20261220-0002, 0.3091, tested_system=fastgpt
    "3e6d1a6e5fd149f5ad9cedcb430bba46",  # RUN-20261221-0003, 0.3227, unknown / partial
    "59961b1b6a73447980c81b092b4156e4",  # RUN-20261221-0010, 0.3227, unknown
    "5c0ed790f4ae45e5a243324551e66772",  # RUN-20261221-0013, 0.3227, unknown
)
PHASE_BATCHES = (
    "4a53ec74bb144725a2dbde51f53c5685",  # RUN-20261218-0009, stage 1, 500 docs
    "ec3d7f5ea5d54bffb89daa1de3c4b214",  # RUN-20261218-0010, stage 2, 900 docs
    "dd67ef47585f4137acf666c039e1a552",  # RUN-20261218-0011, stage 3, 1300 docs
    "aa319cc17e4d473a8caf24d9777b98bf",  # RUN-20261218-0012, stage 4, 1613 docs (frozen)
)
RECALL_METRICS = ("recall_in_domain", "recall_cross_domain", "recall_multi_hop")
_UNKNOWN_TARGETS = frozenset({"", "unknown", "unverified", "unverified-target", "n/a", "na", "none", "null"})
#: Report-store fields that could carry a target system version.  The real
#: 2026-12-20/21 payloads contain none of these (verified read-only).
_VERSION_KEYS = (
    "system_version", "target_version", "tested_version", "target_snapshot", "git_commit",
    "build_version", "release_version",
)


class LineageError(RuntimeError):
    """The requested batch/metric cannot be joined without guessing."""


# ---------------------------------------------------------------------------
# Read-only SQLite helpers
# ---------------------------------------------------------------------------


@contextmanager
def _read_only(path: str | Path) -> Iterator[sqlite3.Connection]:
    resolved = Path(path).resolve(strict=True)
    db = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def _chunks(values: Sequence[str], size: int = 400) -> Iterator[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _json_object(text: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) else None


def _stamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _stamps_equal(left: Any, right: Any) -> bool:
    a, b = _stamp(left), _stamp(right)
    if a is not None and b is not None:
        return a == b
    return left == right


def _dedupe(items: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# Pure classification helpers (also unit-tested without the real databases)
# ---------------------------------------------------------------------------


def classify_corpus_snapshot(
    snapshot: Mapping[str, Any] | None, *,
    expected: Mapping[str, Any] | None = None,
    periods: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare an observed corpus snapshot with the frozen formal snapshot.

    The frozen expectation stays in ``fastgpt_comparability``; this helper only
    reports the relationship (current / historical period / unregistered) and
    the numeric delta so a mismatch is never silently treated as comparable.
    """
    expected = dict(EXPECTED_SNAPSHOT if expected is None else expected)
    periods = dict(PERIOD_SNAPSHOTS if periods is None else periods)
    expected_corpus = str(expected.get("corpus") or "")
    expected_period = dict(periods.get(expected_corpus) or {})
    base = {
        "expected": {
            "corpus": expected_corpus,
            "stage": expected_period.get("stage"),
            "n_docs": expected.get("n_docs"),
            "n_chunks": expected.get("n_chunks"),
            "unique_doc_keys": expected.get("unique_doc_keys"),
            "overlay_docs": expected_period.get("overlay_docs"),
            "source": "fastgpt_comparability.EXPECTED_SNAPSHOT/PERIOD_SNAPSHOTS",
        },
    }
    if not snapshot or not _text(snapshot.get("corpus")):
        return {
            **base,
            "recorded": False,
            "relation": "not_recorded",
            "observed": None,
            "matches_expected_formal_snapshot": False,
            "registered_period": None,
            "period_stage": None,
            "in_registered_periods": False,
            "delta_vs_expected": {},
        }
    observed = {
        "corpus": str(snapshot.get("corpus")),
        "n_docs": snapshot.get("n_docs"),
        "n_chunks": snapshot.get("n_chunks"),
        "unique_doc_keys": snapshot.get("unique_doc_keys", snapshot.get("document_meta_total")),
        "overlay_docs": snapshot.get("overlay_docs"),
    }
    keys = ("corpus", "n_docs", "n_chunks", "unique_doc_keys")
    matches_expected = all(observed.get(key) == expected.get(key) for key in keys)
    period = periods.get(observed["corpus"])
    registered_period = None
    period_counts_match = None
    if period is not None:
        registered_period = {
            "corpus": observed["corpus"],
            "stage": period.get("stage"),
            "n_docs": period.get("n_docs"),
            "n_chunks": period.get("n_chunks"),
            "unique_doc_keys": period.get("unique_doc_keys"),
            "overlay_docs": period.get("overlay_docs"),
        }
        period_counts_match = all(
            observed.get(key) == period.get(key) for key in ("n_docs", "n_chunks", "unique_doc_keys")
        )
    delta = {}
    for key in ("n_docs", "n_chunks", "unique_doc_keys"):
        if observed.get(key) is not None and expected.get(key) is not None:
            delta[key] = int(observed[key]) - int(expected[key])
    if observed.get("overlay_docs") is not None and expected_period.get("overlay_docs") is not None:
        delta["overlay_docs"] = int(observed["overlay_docs"]) - int(expected_period["overlay_docs"])
    if matches_expected:
        relation = "current_formal_expected_snapshot"
    elif period is not None:
        relation = "historical_controlled_growth_period"
    else:
        relation = "unregistered_snapshot"
    return {
        **base,
        "recorded": True,
        "relation": relation,
        "observed": observed,
        "matches_expected_formal_snapshot": matches_expected,
        "registered_period": registered_period,
        "period_stage": period.get("stage") if period else None,
        "period_counts_match": period_counts_match,
        "in_registered_periods": period is not None,
        "delta_vs_expected": delta,
    }


def resolve_target_identity(
    report_tested_system: Any, shared_tested_system: Any, catalog_system: Any,
    *, target_id: str, adapter_id: str | None = None,
) -> dict[str, Any]:
    """Decide whether measurement records actually verify the target identity.

    The adapter catalog may attach ``fg_whitebox`` to the ``fastgpt`` system, but
    three real batches (RUN-20261221-0003/0010/0013) recorded
    ``tested_system=unknown`` in both stores.  A catalog row is not proof that
    the measured system was FastGPT, so both measurement records must name the
    target before the batch can be formally attributed.
    """
    target = str(target_id)
    report_value = _text(report_tested_system)
    shared_value = _text(shared_tested_system)
    catalog_value = _text(catalog_system)

    def _norm(value: str | None) -> str:
        return (value or "").strip().lower()

    report_ok = _norm(report_value) == _norm(target) and _norm(report_value) not in _UNKNOWN_TARGETS
    shared_ok = _norm(shared_value) == _norm(target) and _norm(shared_value) not in _UNKNOWN_TARGETS
    catalog_ok = _norm(catalog_value) == _norm(target) and _norm(catalog_value) not in _UNKNOWN_TARGETS
    verified = bool(report_ok and shared_ok and catalog_ok)
    if verified:
        reason = (
            f"report_store batch.scope.tested_system={report_value}、共享库 scope.tested_system="
            f"{shared_value}，与目标 {target} 一致；适配器目录 system_code={catalog_value}。"
        )
    else:
        missing = []
        if not report_ok:
            missing.append(f"report_store tested_system={report_value or '空'}")
        if not shared_ok:
            missing.append(f"shared scope.tested_system={shared_value or '空'}")
        if not catalog_ok:
            missing.append(f"adapter catalog system_code={catalog_value or '空'}")
        reason = (
            "；".join(missing) + f"。测量记录未将目标核实为 {target}；即使适配器目录归属 {target}，"
            "也不能据此认定被测服务是 FastGPT，不能作为正式可比记录或归因给 FastGPT。"
        )
    return {
        "target_id": target,
        "adapter_id": adapter_id,
        "verified_for_target": verified,
        "report_tested_system": report_value,
        "shared_tested_system": shared_value,
        "catalog_system": catalog_value,
        "reason": reason,
        "formal_effect": (
            "可作为 fastgpt 正式归属候选（仍需 corpus/证据/版本门禁）" if verified else
            "目标身份未核实：正式入口按 incomparable 拒绝，不能归属 fastgpt、不能建单/计收益"
        ),
    }


# ---------------------------------------------------------------------------
# Report-store reader
# ---------------------------------------------------------------------------


def _load_report_batch(db: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    row = db.execute(
        """
        SELECT b.batch_id, b.task_id, b.payload, br.run_id
        FROM eval_batches b
        LEFT JOIN eval_batch_runs br ON br.batch_id = b.batch_id
        WHERE b.batch_id = ?
        """,
        (batch_id,),
    ).fetchone()
    if row is None:
        raise LineageError(f"report_store 中不存在批次 {batch_id}")
    payload = _json_object(row["payload"])
    if not payload:
        raise LineageError(f"report_store 批次 {batch_id} 的 payload 不是有效 JSON 对象")
    task_note = None
    try:
        task_row = db.execute("SELECT payload FROM eval_tasks WHERE task_id = ?", (row["task_id"],)).fetchone()
    except sqlite3.Error:
        task_row = None
    if task_row is not None:
        task_payload = _json_object(task_row["payload"])
        task_batch = _text(_json_object(task_payload.get("task")).get("batch_id"))
        if task_batch and task_batch != batch_id:
            task_note = (
                f"eval_tasks[{row['task_id']}].task.batch_id={task_batch} 指向初始批次，"
                f"不是本批次 {batch_id}；批次→RUN 以 eval_batch_runs 为准，不能从 task 行推断本批 RUN。"
            )
    return {
        "batch_id": str(row["batch_id"]),
        "task_id": str(row["task_id"]),
        "run_id": str(row["run_id"]) if row["run_id"] else None,
        "payload": payload,
        "task_registry_note": task_note,
    }


def _report_evidence_index(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for item in payload.get("evidence") or []:
        if isinstance(item, Mapping) and _text(item.get("evidence_id")):
            index[str(item["evidence_id"])] = dict(item)
    return index


def _report_eval_evidence_ids(
    db: sqlite3.Connection, ids: Sequence[str],
) -> tuple[set[str], bool]:
    found: set[str] = set()
    if not ids:
        return found, True
    try:
        for chunk in _chunks(list(dict.fromkeys(ids))):
            placeholders = ",".join("?" * len(chunk))
            rows = db.execute(
                f"SELECT evidence_id FROM eval_evidence WHERE evidence_id IN ({placeholders})", list(chunk),
            ).fetchall()
            found.update(str(row[0]) for row in rows)
        return found, True
    except sqlite3.Error:
        return found, False


def _corpus_from_report_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    evidence = _report_evidence_index(payload)
    snapshots: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    for evidence_id, item in evidence.items():
        metadata = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        response = metadata.get("response") if isinstance(metadata.get("response"), Mapping) else {}
        stats = response.get("corpus_stats") if isinstance(response.get("corpus_stats"), Mapping) else None
        if not stats or not _text(stats.get("versionHash")):
            continue
        evidence_ids.append(evidence_id)
        snapshots.append({
            "corpus": str(stats.get("versionHash")),
            "n_docs": stats.get("n_docs"),
            "n_chunks": stats.get("n_chunks"),
            "unique_doc_keys": stats.get("document_meta_total"),
            "overlay_docs": stats.get("overlay_docs"),
        })
    if not snapshots:
        return {"recorded": False, "snapshot": None, "evidence_ids": [], "audit_pages": 0,
                "consistent_across_pages": None}
    distinct = {tuple(sorted(item.items())) for item in snapshots}
    return {
        "recorded": True,
        "snapshot": snapshots[0],
        "evidence_ids": evidence_ids,
        "audit_pages": len(snapshots),
        "consistent_across_pages": len(distinct) == 1,
    }


def build_report_value_index(
    report_store: str | Path, *, metric_id: str = "recall_in_domain", digits: int = 4,
) -> dict[str, list[dict[str, Any]]]:
    """Index all batches by a metric's rounded value (for same-value disclosure).

    This is not a ranking: it lists other batches that happen to share the same
    stored value so they cannot be misread as an A recomputation or gain.
    """
    index: dict[str, list[dict[str, Any]]] = {}
    with _read_only(report_store) as db:
        rows = db.execute(
            """
            SELECT b.batch_id, b.task_id, b.payload, br.run_id
            FROM eval_batches b
            LEFT JOIN eval_batch_runs br ON br.batch_id = b.batch_id
            ORDER BY b.batch_id
            """
        ).fetchall()
    for row in rows:
        payload = _json_object(row["payload"])
        if not payload:
            continue
        result = next(
            (
                item for item in payload.get("results") or []
                if isinstance(item, Mapping) and item.get("metric_id") == metric_id
                and _number(item.get("value")) is not None
            ),
            None,
        )
        if result is None:
            continue
        scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
        corpus = _corpus_from_report_payload(payload)
        key = f"{float(result['value']):.{digits}f}"
        index.setdefault(key, []).append({
            "batch_id": str(row["batch_id"]),
            "run_id": str(row["run_id"]) if row["run_id"] else None,
            "task_id": str(row["task_id"]),
            "batch_status": payload.get("status"),
            "tested_system": scope.get("tested_system"),
            "track": scope.get("track"),
            "adapter_id": scope.get("adapter_id"),
            "started_at": payload.get("started_at"),
            "valid_count": (result.get("sample") or {}).get("valid_count"),
            "value": float(result["value"]),
            "corpus": (corpus.get("snapshot") or {}).get("corpus"),
        })
    for rows_for_value in index.values():
        rows_for_value.sort(key=lambda item: (str(item.get("started_at") or ""), item["batch_id"]))
    return index


# ---------------------------------------------------------------------------
# Shared v1.3 reader
# ---------------------------------------------------------------------------


def _load_shared_run(db: sqlite3.Connection, run_code: str) -> dict[str, Any]:
    row = db.execute(
        """
        SELECT r.id, r.run_code, r.started_at, r.finished_at, r.status, r.level,
               r.llm_call_count, r.operator, r.adapter_id, r.adapter_code_snapshot,
               a.adapter_code, a.version AS adapter_version, a.system_id,
               s.system_code
        FROM run r
        JOIN adapter a ON a.id = r.adapter_id
        JOIN system s ON s.id = a.system_id
        WHERE r.run_code = ? AND r.adapter_code_snapshot = a.adapter_code
        """,
        (run_code,),
    ).fetchone()
    if row is None:
        raise LineageError(
            f"shared_v13 找不到 run_code={run_code}，或 adapter_code_snapshot 与适配器目录不一致"
        )
    return {
        "run_pk": int(row["id"]),
        "run_code": str(row["run_code"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": row["status"],
        "level": row["level"],
        "llm_call_count": row["llm_call_count"],
        "operator": row["operator"],
        "adapter_pk": row["adapter_id"],
        "adapter_code": row["adapter_code"],
        "adapter_version": row["adapter_version"],
        "adapter_code_snapshot": row["adapter_code_snapshot"],
        "catalog_system": row["system_code"],
    }


def _scope_dataset_codes(scope: Mapping[str, Any]) -> list[str]:
    raw = scope.get("datasets")
    if not isinstance(raw, list):
        return []
    codes: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            codes.append(item.strip())
        elif isinstance(item, Mapping) and _text(item.get("dataset_id")):
            codes.append(str(item["dataset_id"]))
    return sorted(set(codes))


def _scope_matches(scope: Mapping[str, Any], *, dataset_id: str, track: str) -> bool:
    if track and _text(scope.get("track")) != track:
        return False
    codes = _scope_dataset_codes(scope)
    return dataset_id in codes if dataset_id else bool(codes)


def _load_shared_metric(
    db: sqlite3.Connection, run_pk: int, metric_code: str, *, dataset_id: str, track: str,
) -> dict[str, Any] | None:
    rows = db.execute(
        "SELECT * FROM run_metric WHERE run_id = ? ORDER BY id", (run_pk,),
    ).fetchall()
    matches: list[tuple[sqlite3.Row, dict[str, Any], int, dict[str, Any]]] = []
    for row in rows:
        if str(row["metric_code"]) != metric_code:
            continue
        caliber = _json_object(row["caliber_json"])
        scopes = caliber.get("scopes") if isinstance(caliber.get("scopes"), list) else []
        for index, scope in enumerate(scopes):
            if isinstance(scope, Mapping) and _scope_matches(scope, dataset_id=dataset_id, track=track):
                matches.append((row, caliber, index, dict(scope)))
    if not matches:
        return None
    if len(matches) > 1:
        keys = [f"{m[2]}:{m[3].get('metric_run_id')}" for m in matches]
        raise LineageError(f"指标 {metric_code} 在 track={track}, dataset={dataset_id} 下匹配多个 scope：{keys}")
    row, caliber, index, scope = matches[0]
    return {
        "run_metric_pk": int(row["id"]),
        "metric_code": metric_code,
        "value": row["value"],
        "sample_size": row["sample_size"],
        "status_light": row["status_light"],
        "target_value": row["target_value"],
        "computed_at": row["computed_at"],
        "judge_calls": row["judge_calls"],
        "caliber_top": {key: caliber.get(key) for key in ("schema", "task_id", "diagnostic_id")},
        "scope_index": index,
        "scope": scope,
    }


def _shared_evidence_counts(db: sqlite3.Connection, run_pk: int) -> dict[str, int]:
    rows = db.execute(
        "SELECT evidence_type, COUNT(*) AS c FROM evidence WHERE related_run_id = ? GROUP BY evidence_type",
        (run_pk,),
    ).fetchall()
    return {str(row["evidence_type"]): int(row["c"]) for row in rows}


def _shared_evidence_meta(
    db: sqlite3.Connection, run_pk: int, ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    if not ids:
        return found
    for chunk in _chunks(list(dict.fromkeys(ids))):
        placeholders = ",".join("?" * len(chunk))
        rows = db.execute(
            f"""
            SELECT evidence_code, evidence_type, title, related_run_id
            FROM evidence
            WHERE related_run_id = ? AND evidence_code IN ({placeholders})
            """,
            [run_pk, *chunk],
        ).fetchall()
        for row in rows:
            found[str(row["evidence_code"])] = {
                "evidence_type": row["evidence_type"],
                "title": row["title"],
                "related_run_id": row["related_run_id"],
            }
    return found


def _shared_evidence_detail(
    db: sqlite3.Connection, run_pk: int, codes: Sequence[str],
) -> dict[str, str]:
    details: dict[str, str] = {}
    if not codes:
        return details
    for chunk in _chunks(list(dict.fromkeys(codes))):
        placeholders = ",".join("?" * len(chunk))
        rows = db.execute(
            f"""
            SELECT evidence_code, detail FROM evidence
            WHERE related_run_id = ? AND evidence_code IN ({placeholders})
            """,
            [run_pk, *chunk],
        ).fetchall()
        for row in rows:
            details[str(row["evidence_code"])] = row["detail"]
    return details


def _shared_corpus_snapshot(db: sqlite3.Connection, run_pk: int) -> dict[str, Any]:
    rows = db.execute(
        "SELECT evidence_code, detail FROM evidence WHERE related_run_id = ? AND title = 'audit' ORDER BY id",
        (run_pk,),
    ).fetchall()
    snapshots: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    for row in rows:
        payload = _json_object(row["detail"])
        response = payload.get("response") if isinstance(payload.get("response"), Mapping) else {}
        stats = response.get("corpus_stats") if isinstance(response.get("corpus_stats"), Mapping) else None
        if not stats or not _text(stats.get("versionHash")):
            continue
        evidence_ids.append(str(row["evidence_code"]))
        snapshots.append({
            "corpus": str(stats.get("versionHash")),
            "n_docs": stats.get("n_docs"),
            "n_chunks": stats.get("n_chunks"),
            "unique_doc_keys": stats.get("document_meta_total"),
            "overlay_docs": stats.get("overlay_docs"),
        })
    if not snapshots:
        return {"recorded": False, "snapshot": None, "evidence_ids": [], "audit_pages": 0,
                "consistent_across_pages": None}
    distinct = {tuple(sorted(item.items())) for item in snapshots}
    return {
        "recorded": True,
        "snapshot": snapshots[0],
        "evidence_ids": evidence_ids,
        "audit_pages": len(snapshots),
        "consistent_across_pages": len(distinct) == 1,
    }


# ---------------------------------------------------------------------------
# Evidence lookup and consistency
# ---------------------------------------------------------------------------


def _raw_paths(
    *, batch_id: str, metric_id: str, run_pk: int, scope_key: str | None,
) -> dict[str, str]:
    scope_suffix = f"scopes[scope_key={scope_key}]" if scope_key else "scopes[]"
    return {
        "report_batch": f"report_store.db::eval_batches[batch_id={batch_id}].payload",
        "report_metric": (
            f"report_store.db::eval_batches[batch_id={batch_id}].payload.results[metric_id={metric_id}]"
        ),
        "report_run_mapping": (
            f"report_store.db::eval_batch_runs[batch_id={batch_id}] -> run_id"
        ),
        "shared_run": f"shared_v13.sqlite3::run[run_code={batch_id}] (pk={run_pk})",
        "shared_metric": (
            f"shared_v13.sqlite3::run_metric[run_id={run_pk}, metric_code={metric_id}]"
            f".caliber_json.{scope_suffix}"
        ),
        "shared_evidence": (
            f"shared_v13.sqlite3::evidence[related_run_id={run_pk}, evidence_code=<ref>]"
        ),
        "report_embedded_evidence": (
            f"report_store.db::eval_batches[batch_id={batch_id}].payload.evidence[evidence_id=<ref>]"
        ),
        "report_eval_evidence": "report_store.db::eval_evidence[evidence_id=<ref>]",
    }


def _evidence_lookup(
    *, report_db: sqlite3.Connection, shared_db: sqlite3.Connection,
    payload: Mapping[str, Any], report_metric: Mapping[str, Any],
    run_pk: int, batch_id: str, metric_id: str, scope_key: str | None,
    report_index: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    refs = [str(ref) for ref in report_metric.get("evidence_refs") or [] if _text(ref)]
    scoring_refs = [str(ref) for ref in report_metric.get("scoring_evidence_refs") or [] if _text(ref)]
    all_refs = _dedupe(refs + scoring_refs)
    report_found = {ref for ref in all_refs if ref in report_index}
    eval_ids, eval_table_available = _report_eval_evidence_ids(report_db, all_refs)
    shared_meta = _shared_evidence_meta(shared_db, run_pk, all_refs)
    report_details = _shared_evidence_detail(shared_db, run_pk, scoring_refs)

    def _refs_summary(items: Sequence[str]) -> dict[str, Any]:
        missing_report = [ref for ref in items if ref not in report_index]
        missing_eval = [ref for ref in items if ref not in eval_ids]
        missing_shared = [ref for ref in items if ref not in shared_meta]
        return {
            "count": len(items),
            "unique_count": len(set(items)),
            "report_batch_found": len(items) - len(missing_report),
            "report_eval_evidence_found": len(items) - len(missing_eval),
            "shared_run_found": len(items) - len(missing_shared),
            "all_resolvable": not (missing_report or missing_eval or missing_shared),
            "missing_report_batch": missing_report[:10],
            "missing_report_eval_evidence": missing_eval[:10],
            "missing_shared_run": missing_shared[:10],
        }

    def _sample(ref: str, kind: str) -> dict[str, Any]:
        item = report_index.get(ref) or {}
        metadata = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
        shared = shared_meta.get(ref)
        sample = {
            "kind": kind,
            "evidence_id": ref,
            "report_batch_member": ref in report_index,
            "report_eval_evidence_present": ref in eval_ids,
            "shared_run_present": shared is not None,
            "probe": item.get("probe"),
            "case_id": item.get("case_id"),
            "dataset_id": item.get("dataset_id"),
            "k": item.get("k"),
            "payload_digest": item.get("payload_digest"),
            "shared": shared,
            "raw_paths": {
                "report_batch": f"report_store.db::eval_batches[batch_id={batch_id}].payload.evidence[evidence_id={ref}]",
                "report_eval_evidence": f"report_store.db::eval_evidence[evidence_id={ref}]",
                "shared_evidence": (
                    f"shared_v13.sqlite3::evidence[evidence_code={ref}, related_run_id={run_pk}]"
                ),
            },
        }
        if kind == "scoring":
            report_cases = metadata.get("cases")
            shared_cases = None
            if ref in report_details:
                shared_cases = _json_object(report_details[ref]).get("cases")
            sample["cases"] = {
                "report_count": len(report_cases) if isinstance(report_cases, list) else None,
                "shared_count": len(shared_cases) if isinstance(shared_cases, list) else None,
                "match": (
                    isinstance(report_cases, list) and isinstance(shared_cases, list)
                    and len(report_cases) == len(shared_cases)
                ),
                "first_case_keys": (
                    sorted(report_cases[0].keys()) if isinstance(report_cases, list) and report_cases
                    and isinstance(report_cases[0], Mapping) else []
                ),
            }
        return sample

    samples: dict[str, Any] = {}
    if refs:
        samples["first_retrieve"] = _sample(refs[0], "retrieve")
        if len(refs) > 1:
            samples["last_retrieve"] = _sample(refs[-1], "retrieve")
    if scoring_refs:
        samples["scoring"] = _sample(scoring_refs[0], "scoring")
    return {
        "evidence_refs": _refs_summary(refs),
        "scoring_evidence_refs": _refs_summary(scoring_refs),
        "eval_evidence_table_available": eval_table_available,
        "samples": samples,
        "raw_paths": _raw_paths(
            batch_id=batch_id, metric_id=metric_id, run_pk=run_pk, scope_key=scope_key,
        ),
    }


def _metric_report_view(result: Mapping[str, Any]) -> dict[str, Any]:
    def _pick(mapping: Any, keys: Sequence[str]) -> dict[str, Any]:
        source = mapping if isinstance(mapping, Mapping) else {}
        return {key: source.get(key) for key in keys}

    provenance = result.get("provenance") if isinstance(result.get("provenance"), Mapping) else {}
    datasets = result.get("datasets") if isinstance(result.get("datasets"), list) else []
    return {
        "metric_id": result.get("metric_id"),
        "metric_run_id": result.get("metric_run_id"),
        "name": result.get("name"),
        "value": result.get("value"),
        "value_4dp": f"{float(result['value']):.4f}" if _number(result.get("value")) is not None else None,
        "unit": result.get("unit"),
        "status": result.get("status"),
        "reason": result.get("reason"),
        "confidence_interval": dict(result.get("confidence_interval") or {})
        if isinstance(result.get("confidence_interval"), Mapping) else {},
        "sample": dict(result.get("sample") or {}) if isinstance(result.get("sample"), Mapping) else {},
        "target": dict(result.get("target") or {}) if isinstance(result.get("target"), Mapping) else None,
        "qualification": dict(result.get("qualification") or {})
        if isinstance(result.get("qualification"), Mapping) else {},
        "presentation": dict(result.get("presentation") or {})
        if isinstance(result.get("presentation"), Mapping) else {},
        "coverage": dict(result.get("coverage") or {}) if isinstance(result.get("coverage"), Mapping) else {},
        "record_kind": result.get("record_kind"),
        "tested_system": result.get("tested_system"),
        "track": result.get("track"),
        "question_source": result.get("question_source"),
        "adapter_id": result.get("adapter_id"),
        "task_id": result.get("task_id"),
        "diagnostic_id": result.get("diagnostic_id"),
        "datasets": [dict(item) if isinstance(item, Mapping) else item for item in datasets],
        "dataset_versions": dict(provenance.get("dataset_versions") or {})
        if isinstance(provenance.get("dataset_versions"), Mapping) else {},
        "fingerprints": dict(provenance.get("fingerprints") or {})
        if isinstance(provenance.get("fingerprints"), Mapping) else {},
        "provenance": dict(provenance),
        "evidence_refs": [str(ref) for ref in result.get("evidence_refs") or [] if _text(ref)],
        "scoring_evidence_refs": [
            str(ref) for ref in result.get("scoring_evidence_refs") or [] if _text(ref)
        ],
    }


def _metric_shared_view(
    metric: Mapping[str, Any], point: SharedPoint, *, batch_id: str, run_pk: int,
) -> dict[str, Any]:
    scope = metric["scope"]
    provenance = scope.get("provenance") if isinstance(scope.get("provenance"), Mapping) else {}
    point_export = point.export()
    return {
        "run_metric_pk": metric["run_metric_pk"],
        "run_metric_value": metric["value"],
        "run_metric_sample_size": metric["sample_size"],
        "status_light": metric["status_light"],
        "run_metric_target_value": metric["target_value"],
        "computed_at": metric["computed_at"],
        "caliber_schema": metric["caliber_top"].get("schema"),
        "caliber_task_id": metric["caliber_top"].get("task_id"),
        "caliber_diagnostic_id": metric["caliber_top"].get("diagnostic_id"),
        "scope_index": metric["scope_index"],
        "scope_key": point.scope_key,
        "metric_id": scope.get("metric_id"),
        "metric_run_id": scope.get("metric_run_id"),
        "value": scope.get("value"),
        "value_4dp": f"{float(scope['value']):.4f}" if _number(scope.get("value")) is not None else None,
        "unit": scope.get("unit"),
        "status": scope.get("status"),
        "reason": scope.get("reason"),
        "confidence_interval": dict(scope.get("confidence_interval") or {})
        if isinstance(scope.get("confidence_interval"), Mapping) else {},
        "sample": dict(scope.get("sample") or {}) if isinstance(scope.get("sample"), Mapping) else {},
        "target": dict(scope.get("target") or {}) if isinstance(scope.get("target"), Mapping) else None,
        "qualification": dict(scope.get("qualification") or {})
        if isinstance(scope.get("qualification"), Mapping) else {},
        "presentation": dict(scope.get("presentation") or {})
        if isinstance(scope.get("presentation"), Mapping) else {},
        "coverage": dict(scope.get("coverage") or {}) if isinstance(scope.get("coverage"), Mapping) else {},
        "record_kind": scope.get("record_kind"),
        "tested_system": scope.get("tested_system"),
        "track": scope.get("track"),
        "question_source": scope.get("question_source"),
        "adapter_id": scope.get("adapter_id"),
        "task_id": scope.get("task_id"),
        "diagnostic_id": scope.get("diagnostic_id") or metric["caliber_top"].get("diagnostic_id"),
        "datasets": [dict(item) if isinstance(item, Mapping) else item for item in scope.get("datasets") or []],
        "dataset_versions": dict(provenance.get("dataset_versions") or {})
        if isinstance(provenance.get("dataset_versions"), Mapping) else {},
        "fingerprints": dict(provenance.get("fingerprints") or {})
        if isinstance(provenance.get("fingerprints"), Mapping) else {},
        "provenance": dict(provenance),
        "evidence_refs_count": len(scope.get("evidence_refs") or []),
        "scoring_evidence_refs": [
            str(ref) for ref in scope.get("scoring_evidence_refs") or [] if _text(ref)
        ],
        "shared_point_status": point.status,
        "shared_point_reason": point.reason,
        "comparison_issue": point.comparison_issue,
        "qualification_reportable": point.reportable,
        "qualification_reason": point.qualification_reason,
        "sample_eligible": point.sample_eligible,
        "coverage_complete": point.coverage_complete,
        "effective_target": (
            {
                "value": point.effective_target.value,
                "relation": point.effective_target.relation,
                "tolerance_pp": point.effective_target.tolerance_pp,
                "source": point.effective_target.source,
                "effective_from": point.effective_target.effective_from,
                "effective_to": point.effective_target.effective_to,
            } if point.effective_target is not None else None
        ),
        "shared_point": point_export,
        "raw_paths": {
            "run_metric": f"shared_v13.sqlite3::run_metric[run_id={run_pk}, metric_code={metric['metric_code']}]",
            "run_dataset": f"shared_v13.sqlite3::run_dataset[run_id={run_pk}]",
            "evidence": f"shared_v13.sqlite3::evidence[related_run_id={run_pk}]",
        },
        "batch_id": batch_id,
    }


def _compare_metric(report: Mapping[str, Any], shared: Mapping[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def _add(name: str, left: Any, right: Any) -> None:
        checks.append({"name": name, "report": left, "shared": right, "ok": left == right})

    def _float(value: Any) -> float | None:
        return round(float(value), 12) if _number(value) is not None else None

    _add("value", _float(report.get("value")), _float(shared.get("value")))
    _add("unit", report.get("unit"), shared.get("unit"))
    _add("valid_count", (report.get("sample") or {}).get("valid_count"),
         (shared.get("sample") or {}).get("valid_count"))
    _add("total_count", (report.get("sample") or {}).get("total_count"),
         (shared.get("sample") or {}).get("total_count"))
    _add("ci_lower", _float((report.get("confidence_interval") or {}).get("lower")),
         _float((shared.get("confidence_interval") or {}).get("lower")))
    _add("ci_upper", _float((report.get("confidence_interval") or {}).get("upper")),
         _float((shared.get("confidence_interval") or {}).get("upper")))
    _add("reportable", (report.get("qualification") or {}).get("reportable"),
         (shared.get("qualification") or {}).get("reportable"))
    _add("record_kind", report.get("record_kind"), shared.get("record_kind"))
    _add("tested_system", report.get("tested_system"), shared.get("tested_system"))
    _add("track", report.get("track"), shared.get("track"))
    _add("adapter_id", report.get("adapter_id"), shared.get("adapter_id"))
    _add("dataset_versions", report.get("dataset_versions"), shared.get("dataset_versions"))
    _add("fingerprints", report.get("fingerprints"), shared.get("fingerprints"))
    _add("target_value", _float((report.get("target") or {}).get("value")),
         _float((shared.get("target") or {}).get("value")))
    _add("coverage_complete", (report.get("coverage") or {}).get("complete"),
         (shared.get("coverage") or {}).get("complete"))
    _add("sample_eligible", (report.get("presentation") or {}).get("eligible_by_sample_size"),
         (shared.get("presentation") or {}).get("eligible_by_sample_size"))
    _add("evidence_refs_count", len(report.get("evidence_refs") or []),
         int(shared.get("evidence_refs_count") or 0))
    _add("scoring_evidence_refs_count", len(report.get("scoring_evidence_refs") or []),
         len(shared.get("scoring_evidence_refs") or []))
    mismatches = [item["name"] for item in checks if not item["ok"]]
    return {"ok": not mismatches, "mismatches": mismatches, "checks": checks}


# ---------------------------------------------------------------------------
# Perception preview / formal gate / signals
# ---------------------------------------------------------------------------


def _trim_anchor(anchor: AnchorAssessment) -> dict[str, Any]:
    metrics = []
    for metric in anchor.metrics:
        metrics.append({
            key: metric.get(key) for key in (
                "metric", "stored_value", "recomputed_value", "recomputed_hits",
                "recomputed_cases", "ok", "reasons",
            ) if key in metric
        })
    return {
        "eligible": anchor.eligible,
        "kind": anchor.kind,
        "reasons": list(anchor.reasons),
        "datasets": list(anchor.datasets),
        "evidence_refs": anchor.evidence_refs,
        "scoring_refs": anchor.scoring_refs,
        "total_cases": anchor.total_cases,
        "metrics": metrics,
        "expected": dict(anchor.expected),
        "source": "openkb_eval.evolve.anchor_qualification.assess_formal_anchor",
    }


def _trim_comparability(report: ComparabilityReport) -> dict[str, Any]:
    metrics = []
    for metric in report.metrics:
        metrics.append({
            key: metric.get(key) for key in (
                "metric", "dataset", "stored_value", "recomputed_hits", "scoring_sum_hits",
                "unique_gold_docs", "gold_docs_found_in_returns", "rule", "ok",
            ) if key in metric
        })
    return {
        "classification": report.classification,
        "formal_scoring_eligible": report.formal_scoring_eligible,
        "reasons": list(report.reasons),
        "warnings": list(report.warnings),
        "snapshot": dict(report.snapshot),
        "counts": dict(report.counts),
        "metrics": metrics,
        "source": "openkb_eval.evolve.fastgpt_comparability.assess_fastgpt_run",
    }


def _preview_summary(review_result: Mapping[str, Any]) -> dict[str, Any]:
    assessment = review_result.get("assessment") if isinstance(review_result.get("assessment"), Mapping) else {}
    incident = assessment.get("incident") if isinstance(assessment.get("incident"), Mapping) else None
    detail = assessment.get("detail") if isinstance(assessment.get("detail"), Mapping) else {}
    issues = []
    for issue in detail.get("metric_issues") or []:
        if not isinstance(issue, Mapping):
            continue
        issues.append({
            key: issue.get(key) for key in ("metric_id", "scope_key", "status", "reason", "error_kind",
                                            "source_status", "granularity", "batch_id", "period")
            if issue.get(key) is not None
        })
    return {
        "source": "openkb_eval.evolve.shared_review.review",
        "preview": True,
        "is_mock_context": True,
        "incident_persisted": bool(review_result.get("incident_persisted")),
        "outcome": assessment.get("outcome"),
        "reason": assessment.get("reason"),
        "rules_version": review_result.get("rules_version"),
        "rules_sha256": review_result.get("rules_sha256"),
        "review_pending": review_result.get("review_pending"),
        "llm_calls": review_result.get("llm_calls"),
        "rule_results": list(assessment.get("rule_results") or []),
        "metric_issues": issues,
        "would_be_incident": (
            {
                "incident_id": incident.get("incident_id"),
                "target_id": incident.get("target_id"),
                "trigger_type": incident.get("trigger_type"),
                "metric_ids": list(incident.get("metric_ids") or []),
                "rule_refs": list(incident.get("rule_refs") or []),
                "summary": incident.get("summary"),
                "evidence_refs_count": len(incident.get("evidence_refs") or []),
                "preview_only": True,
            } if incident else None
        ),
        "comparability": dict(review_result.get("comparability") or {})
        if isinstance(review_result.get("comparability"), Mapping) else None,
    }


def _signal(
    classification: str, code: str, detail: str, *, formal_effect: str | None = None,
    evidence: Mapping[str, Any] | None = None, **extra: Any,
) -> dict[str, Any]:
    return {
        "class": classification,
        "code": code,
        "detail": detail,
        "formal_effect": formal_effect,
        "evidence": dict(evidence or {}),
        **extra,
    }


def _build_signals(
    *, points: Sequence[SharedPoint], ruleset: RuleSet, preview: Mapping[str, Any],
    anchor: AnchorAssessment, comparability: ComparabilityReport | None,
    target_identity: Mapping[str, Any], corpus: Mapping[str, Any],
    version_audit: Mapping[str, Any] | None, primary_metric: str,
    report_metric_views: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    anchor_points = [point for point in points]
    point_by_metric: dict[str, list[SharedPoint]] = {}
    for point in anchor_points:
        point_by_metric.setdefault(point.metric_id, []).append(point)
    covered = {
        metric_id for rule in ruleset.rules if rule.enabled
        for metric_id in rule.applies_to.metric_ids
    }
    present = sorted({point.metric_id for point in anchor_points})
    violated = sorted(set(present) - covered)

    # --- incomparable: target identity -----------------------------------
    if not target_identity.get("verified_for_target"):
        signals.append(_signal(
            "incomparable", "TARGET_IDENTITY_UNVERIFIED", str(target_identity.get("reason")),
            formal_effect="不能把测量结果归属 fastgpt；正式入口按 incomparable 拒绝，不建单、不计收益。",
            evidence={
                "report_store_tested_system": target_identity.get("report_tested_system"),
                "shared_scope_tested_system": target_identity.get("shared_tested_system"),
                "adapter_catalog_system": target_identity.get("catalog_system"),
                "target_id": target_identity.get("target_id"),
            },
        ))

    # --- incomparable: corpus snapshot -----------------------------------
    relation = corpus.get("relation")
    observed = corpus.get("observed") or {}
    expected = corpus.get("expected") or {}
    if relation == "not_recorded":
        signals.append(_signal(
            "missing", "CORPUS_SNAPSHOT_NOT_RECORDED",
            "未记录 corpus_stats 审计快照，无法核对语料版本。",
            formal_effect="不可比/未就绪；不能执行正式判定。",
        ))
    elif relation == "historical_controlled_growth_period":
        period = corpus.get("registered_period") or {}
        signals.append(_signal(
            "incomparable", "CORPUS_HISTORICAL_PERIOD",
            f"语料快照 {observed.get('corpus')} 是四期受控增长第 {corpus.get('period_stage')} 期"
            f"（{observed.get('n_docs')} docs/{observed.get('n_chunks')} chunks），不是当前冻结正式快照 "
            f"{expected.get('corpus')}（{expected.get('n_docs')} docs）；仅可作历史回放/诊断。",
            formal_effect="非当前正式快照：不能用于当前正式收益判断/建单。",
            evidence={"observed": observed, "registered_period": period, "expected": expected},
        ))
    elif relation == "unregistered_snapshot":
        delta = corpus.get("delta_vs_expected") or {}
        delta_text = "，".join(f"{key} {value:+d}" for key, value in delta.items() if isinstance(value, int))
        signals.append(_signal(
            "incomparable", "CORPUS_SNAPSHOT_NOT_REGISTERED",
            f"语料快照 {observed.get('corpus')}（{observed.get('n_docs')} docs/{observed.get('n_chunks')} "
            f"chunks/{observed.get('unique_doc_keys')} keys）不在四期已登记快照中；代码期望的当前正式"
            f"快照为 {expected.get('corpus')}（{expected.get('n_docs')} docs/{expected.get('n_chunks')} "
            f"chunks/{expected.get('unique_doc_keys')} keys），差异：{delta_text or '见 delta'}。"
            "该快照是否可作为正式快照尚未登记，本探针不修改门禁/期望。",
            formal_effect="anchor qualification 因语料指纹不符失败；正式入口按 incomparable 拒绝。",
            evidence={"observed": observed, "expected": expected, "delta": delta},
        ))

    # --- comparability reasons not already represented -------------------
    handled_prefixes = ("语料快照",)
    for reason in list(comparability.reasons if comparability is not None else []):
        if any(reason.startswith(prefix) for prefix in handled_prefixes):
            continue
        if "tested_system=" in reason:
            continue
        if "没有评分记录" in reason:
            signals.append(_signal(
                "missing", "SCORING_CASES_MISSING", reason,
                formal_effect="逐题评分证据不完整，不能作为正式可比记录。",
                evidence={"source": "fastgpt_comparability.reasons"},
            ))
            continue
        signals.append(_signal(
            "incomparable", "COMPARABILITY_GATE_REASON", reason,
            formal_effect="FastGPT 正式可比性门禁拒绝。",
            evidence={"source": "fastgpt_comparability.reasons"},
        ))

    # --- missing: rule-covered non-measurable points ---------------------
    for metric_id in sorted(covered & set(point_by_metric)):
        for point in point_by_metric[metric_id]:
            if point.status == "MEASURABLE" and not point.comparison_issue:
                continue
            reason = point.reason or point.comparison_issue or point.source_status
            signals.append(_signal(
                "missing", f"POINT_{point.status}",
                f"{metric_id}（{point.scope_key}）不可判定：{reason}",
                formal_effect="该指标不参与规则判定；若为唯一目标指标则无法建单。",
                evidence={
                    "metric_id": metric_id,
                    "scope_key": point.scope_key,
                    "source_status": point.source_status,
                    "valid_count": point.sample.get("valid_count"),
                    "total_count": point.sample.get("total_count"),
                    "sample_eligible": point.sample_eligible,
                    "reportable": point.reportable,
                    "coverage_complete": point.coverage_complete,
                    "comparison_issue": point.comparison_issue,
                },
            ))

    # --- missing: failed probe metrics (outside active rules) ------------
    failed = [point for point in anchor_points if point.source_status == "failed" or point.status == "FAILED"]
    if failed:
        by_reason: dict[str, list[str]] = {}
        for point in failed:
            by_reason.setdefault(point.reason or "失败（无上游原因）", []).append(point.metric_id)
        for reason, metric_ids in by_reason.items():
            signals.append(_signal(
                "missing", "PROBE_INCOMPLETE",
                f"{len(metric_ids)} 个指标因探针未完成而缺测：{', '.join(sorted(metric_ids))}；原因：{reason}",
                formal_effect="这些指标无有效结果（不属于当前生效召回规则覆盖范围）；不得当作 0 或正常值。",
                evidence={
                    "metric_ids": sorted(metric_ids),
                    "shared_point_status": "FAILED",
                    "source_status": "failed",
                    "valid_count": 0,
                },
            ))

    # --- unsupported: no active incident rule ----------------------------
    if violated:
        signals.append(_signal(
            "unsupported", "NO_APPLICABLE_RULE",
            f"当前生效规则仅覆盖 {sorted(covered)}；其余 {len(violated)} 个已记录指标无适用规则，"
            f"不参与 Incident 判定：{', '.join(violated)}。",
            formal_effect="这些指标只能作观测/诊断，不能据其触发或阻断 Incident；非规则不支持即指标不支持。",
            evidence={
                "covered_metrics": sorted(covered),
                "uncovered_metrics": violated,
                "rules_version": ruleset.rules_version,
                "uncovered_statuses": {
                    metric: sorted({p.status for p in point_by_metric[metric]})
                    for metric in violated
                },
            },
        ))

    # --- unsupported: target version read interface ----------------------
    if version_audit is not None:
        target_version = version_audit.get("target_version") or {}
        if target_version.get("status") != "observed":
            signals.append(_signal(
                "unsupported", "TARGET_VERSION_READ_UNSUPPORTED",
                str(target_version.get("reason") or "目标真实版本不可得。"),
                formal_effect=(
                    "不能证明测量的目标版本；正式版本比较/收益判定不可用，只保留只读/工程测量能力。"
                ),
                evidence={
                    "target_id": version_audit.get("target_id"),
                    "reason_code": target_version.get("reason_code"),
                    "comparison": version_audit.get("comparison"),
                    "baseline_is_wiki_state_digest": version_audit.get("baseline_is_wiki_state_digest"),
                },
            ))
        elif version_audit.get("comparison", {}).get("allowed") is False:
            signals.append(_signal(
                "incomparable", "TARGET_VERSION_MISMATCH",
                str(version_audit.get("comparison", {}).get("reason")),
                formal_effect="版本来源不一致，正式版本比较不可用。",
                evidence=version_audit.get("comparison"),
            ))

    # --- actual anomaly: matched rules (preview only) --------------------
    rules_by_ref = {rule.ref(): rule for rule in ruleset.rules}
    for result in preview.get("rule_results") or []:
        if not isinstance(result, Mapping) or not result.get("matched"):
            continue
        metric_id = str(result.get("metric_id") or "")
        rule = rules_by_ref.get(
            f"{result.get('rule_id')}@{result.get('rule_version')}"
        )
        report_metric = report_metric_views.get(metric_id, {})
        value = report_metric.get("value")
        target = report_metric.get("target") or {}
        threshold = rule.threshold_value if rule is not None else None
        window = rule.window_periods if rule is not None else None
        threshold_type = rule.threshold_type.value if rule is not None else None
        window_note = (
            "窗口=1，属单期目标线未达标，不是同快照周环比下滑结论"
            if window == 1 else f"窗口={window}，按规则比较"
        )
        signals.append(_signal(
            "actual_anomaly", "BELOW_TARGET_THRESHOLD" if threshold_type == "below" else "RULE_MATCHED",
            f"{metric_id} 记录值 {float(value):.4f} 低于规则阈值 {threshold}（{result.get('rule_id')}@{result.get('rule_version')}）；"
            f"最新值低于目标线 {target.get('value')}。{window_note}。预演命中，但正式入口未建单/未落库。",
            formal_effect="仅规则预演命中；正式入口未满足（不可比/未就绪）。不能作为已确认 Incident 或收益结论。",
            evidence={
                "metric_id": metric_id,
                "value": value,
                "threshold": threshold,
                "threshold_type": threshold_type,
                "window_periods": window,
                "target_line": target,
                "rule_ref": f"{result.get('rule_id')}@{result.get('rule_version')}",
                "scope_key": result.get("scope_key"),
                "preview_only": True,
                "incident_persisted": False,
            },
            scope="preview_only",
        ))

    outcome = str(preview.get("outcome") or "")
    matched = [r for r in preview.get("rule_results") or [] if isinstance(r, Mapping) and r.get("matched")]
    rule_summary = {
        "rules_version": ruleset.rules_version,
        "rules_file_sha256": ruleset.file_sha256,
        "covered_metrics": sorted(covered),
        "preview_outcome": outcome,
        "matched_rules": [f"{r.get('rule_id')}@{r.get('rule_version')}" for r in matched],
        "matched_metrics": [str(r.get("metric_id")) for r in matched],
        "rule_results": [
            {
                **{key: r.get(key) for key in ("rule_id", "rule_version", "metric_id", "matched", "status",
                                               "reason", "scope_key")},
                "threshold": (
                    rules_by_ref.get(f"{r.get('rule_id')}@{r.get('rule_version')}").threshold_value
                    if f"{r.get('rule_id')}@{r.get('rule_version')}" in rules_by_ref else None
                ),
                "threshold_type": (
                    rules_by_ref.get(f"{r.get('rule_id')}@{r.get('rule_version')}").threshold_type.value
                    if f"{r.get('rule_id')}@{r.get('rule_version')}" in rules_by_ref else None
                ),
                "window_periods": (
                    rules_by_ref.get(f"{r.get('rule_id')}@{r.get('rule_version')}").window_periods
                    if f"{r.get('rule_id')}@{r.get('rule_version')}" in rules_by_ref else None
                ),
            }
            for r in preview.get("rule_results") or [] if isinstance(r, Mapping)
        ],
    }
    return signals, rule_summary


def _attribute_same_value(
    *, value: float | None, batch_id: str, value_index: Mapping[str, Sequence[Mapping[str, Any]]],
    digits: int = 4,
) -> dict[str, Any]:
    key = f"{float(value):.{digits}f}" if value is not None else None
    candidates = [
        dict(item) for item in (value_index.get(key) or []) if item.get("batch_id") != batch_id
    ] if key is not None else []
    return {
        "evidence_grade": "report_store_and_shared_v13_records_read_only",
        "is_a_recompute": "not_established",
        "is_benefit_or_gain_evidence": False,
        "same_value_candidates": candidates,
        "same_value_key": key,
        "note": (
            "仅按记录核对；同值批次只是并列事实，不构成 A 的重算、提升或收益证据。"
            "未取得 A 侧运行索引/任务关联，不能把任何同值历史批次认作 A 的重算。"
        ),
    }


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


def build_measurement_lineage(
    *,
    report_store: str | Path,
    shared_db: str | Path,
    batch_id: str,
    rules_path: str | Path,
    qa_path: str | Path | None = None,
    root: str | Path | None = None,
    target_id: str = "fastgpt",
    adapter_id: str = "fg_whitebox",
    track: str = "PUBLIC",
    dataset_id: str = "QA-D1",
    primary_metric: str = "recall_in_domain",
    metric_ids: Sequence[str] = RECALL_METRICS,
    ruleset: RuleSet | None = None,
    value_index: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    version_audit: VersionSourceAudit | Mapping[str, Any] | None = None,
    include_perceive: bool = True,
) -> dict[str, Any]:
    """Build one verifiable report-batch -> metric -> Perception lineage."""
    root_path = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[3]
    report_path, shared_path, rules_file = Path(report_store), Path(shared_db), Path(rules_path)
    for label, path in (("report_store", report_path), ("shared_db", shared_path), ("rules", rules_file)):
        if not path.is_file():
            raise LineageError(f"{label} 不存在：{path}")
    rules = ruleset or load_ruleset(rules_file)
    metric_ids = tuple(dict.fromkeys(str(item) for item in metric_ids))
    if primary_metric not in metric_ids:
        metric_ids = (primary_metric, *metric_ids)
    if value_index is None:
        value_index = build_report_value_index(report_path, metric_id=primary_metric)
    audit_dict: dict[str, Any] | None = None
    if version_audit is not None:
        audit_dict = version_audit.to_dict() if hasattr(version_audit, "to_dict") else dict(version_audit)
    elif target_id == "fastgpt":
        from openkb_eval.evolve.target_version_provenance import audit_version_sources

        audit_dict = audit_version_sources({}, target_id=target_id).to_dict()

    # ---- read both stores -------------------------------------------------
    with _read_only(report_path) as report_db:
        report_batch = _load_report_batch(report_db, batch_id)
        report_index = _report_evidence_index(report_batch["payload"])
        report_payload = report_batch["payload"]
        report_scope = report_payload.get("scope") if isinstance(report_payload.get("scope"), Mapping) else {}
        report_results = {
            str(item["metric_id"]): item for item in report_payload.get("results") or []
            if isinstance(item, Mapping) and _text(item.get("metric_id"))
        }
        missing_report_metrics = [m for m in metric_ids if m not in report_results]
        if primary_metric not in report_results:
            raise LineageError(f"report_store 批次 {batch_id} 缺少主指标 {primary_metric}")
        report_metric_views = {m: _metric_report_view(report_results[m]) for m in metric_ids if m in report_results}
        report_corpus = _corpus_from_report_payload(report_payload)
        report_evidence_probe_counts = dict(Counter(
            str(item.get("probe")) for item in report_payload.get("evidence") or []
            if isinstance(item, Mapping) and item.get("probe")
        ))
        report_version_fields = {
            key: report_payload.get(key) for key in _VERSION_KEYS if report_payload.get(key) is not None
        }
        for result in report_payload.get("results") or []:
            if isinstance(result, Mapping):
                for key in _VERSION_KEYS:
                    if result.get(key) is not None:
                        report_version_fields[f"results[].{key}"] = result.get(key)
        report_task_id = report_batch["task_id"]
        report_run_id = report_batch["run_id"]
        report_task_note = report_batch["task_registry_note"]

    with _read_only(shared_path) as shared_db_conn:
        shared_run = _load_shared_run(shared_db_conn, batch_id)
        run_pk = shared_run["run_pk"]
        shared_evidence_counts = _shared_evidence_counts(shared_db_conn, run_pk)
        shared_corpus = _shared_corpus_snapshot(shared_db_conn, run_pk)
        shared_metrics_raw: dict[str, dict[str, Any] | None] = {
            metric_id: _load_shared_metric(
                shared_db_conn, run_pk, metric_id, dataset_id=dataset_id, track=track,
            ) for metric_id in metric_ids
        }
        shared_metric_views: dict[str, dict[str, Any]] = {}
        evidence_lookups: dict[str, dict[str, Any]] = {}
        consistency: dict[str, dict[str, Any]] = {}
        # Placeholder points are filled after loading the batch through shared_input.
        run_datasets = {
            str(row["dataset_code"]): {
                "dataset_code": row["dataset_code"],
                "dataset_version": row["dataset_version"],
            }
            for row in shared_db_conn.execute(
                "SELECT dataset_code, dataset_version FROM run_dataset WHERE run_id = ?", (run_pk,)
            )
        }
        # Evidence lookups only need the shared/read connections, so build them here.
        # SharedPoint objects are matched afterwards by scope key.

    # ---- load normalized Perception input --------------------------------
    shared_batch: SharedBatch = load_shared_batch(shared_path, batch_id, rules)
    anchor_points = [point for point in shared_batch.points if point.run_code == batch_id]
    by_metric_points: dict[str, list[SharedPoint]] = {}
    for point in anchor_points:
        by_metric_points.setdefault(point.metric_id, []).append(point)

    def _point_for(metric_id: str, metric: Mapping[str, Any]) -> SharedPoint:
        candidates = by_metric_points.get(metric_id) or []
        if not candidates:
            raise LineageError(f"shared_input 未产生 {metric_id} 的锚点分项")
        scope_key = metric.get("scope_key")
        for point in candidates:
            if scope_key and point.scope_key == scope_key:
                return point
        if len(candidates) == 1:
            return candidates[0]
        raise LineageError(f"无法唯一匹配 {metric_id} 的锚点分项（scope_key={scope_key}）")

    with _read_only(report_path) as report_db, _read_only(shared_path) as shared_db_conn:
        for metric_id in metric_ids:
            metric = shared_metrics_raw.get(metric_id)
            if metric is None:
                continue
            point = _point_for(metric_id, metric)
            shared_view = _metric_shared_view(metric, point, batch_id=batch_id, run_pk=run_pk)
            shared_metric_views[metric_id] = shared_view
            report_view = report_metric_views.get(metric_id)
            if report_view is not None:
                consistency[metric_id] = _compare_metric(report_view, shared_view)
                evidence_lookups[metric_id] = _evidence_lookup(
                    report_db=report_db, shared_db=shared_db_conn, payload=report_payload,
                    report_metric=report_view, run_pk=run_pk, batch_id=batch_id,
                    metric_id=metric_id, scope_key=shared_view.get("scope_key"),
                    report_index=report_index,
                )

    # ---- corpus / target identity ----------------------------------------
    # Prefer the shared audit snapshot (the same source comparability uses);
    # fall back to the report-store embedded audit evidence.
    audit_snapshot_source = "shared_v13" if shared_corpus.get("recorded") else (
        "report_store" if report_corpus.get("recorded") else None
    )
    observed_snapshot = (
        shared_corpus.get("snapshot") if shared_corpus.get("recorded") else report_corpus.get("snapshot")
    )
    corpus_relation = classify_corpus_snapshot(observed_snapshot)
    corpus = {
        "source": audit_snapshot_source,
        "report_store": report_corpus,
        "shared_db": shared_corpus,
        "stores_agree": bool(
            report_corpus.get("recorded") and shared_corpus.get("recorded")
            and (report_corpus.get("snapshot") or {}) == (shared_corpus.get("snapshot") or {})
        ),
        **corpus_relation,
        "note": (
            "observed snapshot 来自同一 RUN 的 audit evidence；期望值只读自 "
            "fastgpt_comparability.EXPECTED_SNAPSHOT/PERIOD_SNAPSHOTS，本探针不修改期望或门禁。"
        ),
    }
    target_identity = resolve_target_identity(
        report_scope.get("tested_system"),
        (shared_metrics_raw.get(primary_metric) or {}).get("scope", {}).get("tested_system")
        if shared_metrics_raw.get(primary_metric) else None,
        shared_run["catalog_system"], target_id=target_id, adapter_id=adapter_id,
    )
    if not target_identity.get("verified_for_target") and shared_metrics_raw.get(primary_metric):
        # Ensure the shared scope value is filled even when the metric lookup is odd.
        scope_ts = (shared_metrics_raw[primary_metric] or {}).get("scope", {}).get("tested_system")
        target_identity["shared_tested_system"] = scope_ts
    target_identity["adapter_catalog_matches_config"] = (
        shared_run["adapter_code"] == adapter_id
        and shared_run["adapter_code_snapshot"] == adapter_id
    )

    primary_scope = (shared_metrics_raw.get(primary_metric) or {}).get("scope") or {}
    report_primary = report_metric_views.get(primary_metric) or {}
    dataset_versions_report = report_primary.get("dataset_versions") or {}
    dataset_versions_shared = (shared_metric_views.get(primary_metric) or {}).get("dataset_versions") or {}
    dataset_fingerprints = (shared_metric_views.get(primary_metric) or {}).get("fingerprints") or {}
    fingerprint_for_dataset = dataset_fingerprints.get(dataset_id) or {}
    report_target = report_primary.get("target") or {}
    effective_target = (shared_metric_views.get(primary_metric) or {}).get("effective_target")
    target_line = {
        "report_store_target": report_target,
        "shared_scope_target": (shared_metric_views.get(primary_metric) or {}).get("target"),
        "effective_metric_target": effective_target,
        "target_value_matches": (
            _number(report_target.get("value")) is not None
            and _number((shared_metric_views.get(primary_metric) or {}).get("target", {}).get("value"))
            is not None
            and round(float(report_target["value"]), 12)
            == round(float((shared_metric_views[primary_metric]["target"] or {})["value"]), 12)
        ),
        "note": "有效目标线取自 shared v1.3 metric_target（按批次 started_at 匹配）；report_store 的 target 为上游结果快照。",
    }

    identification = {
        "dataset": {
            "dataset_id": dataset_id,
            "report_version": dataset_versions_report.get(dataset_id),
            "shared_version": dataset_versions_shared.get(dataset_id),
            "versions_match": dataset_versions_report.get(dataset_id) == dataset_versions_shared.get(dataset_id),
            "fingerprint_corpus": fingerprint_for_dataset.get("corpus"),
            "fingerprint_dataset": fingerprint_for_dataset.get("dataset"),
            "dataset_version_in_report": dataset_versions_report,
            "dataset_version_in_shared": dataset_versions_shared,
        },
        "data_scope": {
            "report_batch_scope": dict(report_scope),
            "shared_scope_track": primary_scope.get("track"),
            "shared_scope_tested_system": primary_scope.get("tested_system"),
            "shared_scope_question_source": primary_scope.get("question_source"),
            "shared_scope_datasets": primary_scope.get("datasets"),
            "question_source_note": (
                "report_store batch.scope.question_source 为 null，shared v1.3 scope 记为 "
                f"{primary_scope.get('question_source')!r}；为读取侧归一化差异，不影响 dataset/track 识别。"
            ),
        },
        "target": target_identity,
        "adapter": {
            "configured_adapter_id": adapter_id,
            "report_scope_adapter_id": report_scope.get("adapter_id"),
            "shared_run_adapter_code": shared_run["adapter_code"],
            "shared_run_adapter_snapshot": shared_run["adapter_code_snapshot"],
            "adapter_version": shared_run["adapter_version"],
            "catalog_system": shared_run["catalog_system"],
            "matches": (
                report_scope.get("adapter_id") == adapter_id
                and shared_run["adapter_code"] == adapter_id
                and shared_run["adapter_code_snapshot"] == adapter_id
            ),
        },
        "track": {
            "configured": track,
            "report_store": report_scope.get("track"),
            "shared_scope": primary_scope.get("track"),
            "matches": report_scope.get("track") == track and primary_scope.get("track") == track,
        },
        "task": {
            "report_task_id": report_task_id,
            "shared_caliber_task_id": (shared_metrics_raw.get(primary_metric) or {}).get("caliber_top", {}).get("task_id"),
            "note": report_task_note,
        },
        "target_line": target_line,
        "corpus": corpus,
    }

    # ---- mapping / consistency checks ------------------------------------
    report_started = report_payload.get("started_at")
    shared_run_metric_computed = (shared_metrics_raw.get(primary_metric) or {}).get("computed_at")
    mapping = {
        "report_batch_to_run": {
            "source": "report_store.db:eval_batch_runs",
            "report_run_id": report_run_id,
            "ok": report_run_id is not None,
        },
        "report_to_shared_run": {
            "rule": "report batch_id == shared run.run_code; adapter_code_snapshot == adapter catalog",
            "report_batch_id": batch_id,
            "shared_run_pk": run_pk,
            "shared_run_code": shared_run["run_code"],
            "started_at_equal": _stamps_equal(report_started, shared_run["started_at"]),
            "finished_at_equal": _stamps_equal(report_payload.get("finished_at"), shared_run["finished_at"]),
            "primary_metric_computed_at_equals_report_finished": _stamps_equal(
                report_payload.get("finished_at"), shared_run_metric_computed,
            ),
            "report_started_at": report_started,
            "shared_started_at": shared_run["started_at"],
            "report_finished_at": report_payload.get("finished_at"),
            "shared_finished_at": shared_run["finished_at"],
            "shared_metric_computed_at": shared_run_metric_computed,
        },
        "task_registry_note": report_task_note,
    }
    mapping["ok"] = bool(
        mapping["report_batch_to_run"]["ok"]
        and mapping["report_to_shared_run"]["started_at_equal"]
        and mapping["report_to_shared_run"]["finished_at_equal"]
        and mapping["report_to_shared_run"]["primary_metric_computed_at_equals_report_finished"]
    )
    mapping_checks = [
        {"name": "report_batch_to_run", "ok": mapping["report_batch_to_run"]["ok"],
         "detail": mapping["report_batch_to_run"]["report_run_id"]},
        {"name": "started_at_equal", "ok": mapping["report_to_shared_run"]["started_at_equal"],
         "detail": f"{report_started} vs {shared_run['started_at']}"},
        {"name": "finished_at_equal", "ok": mapping["report_to_shared_run"]["finished_at_equal"],
         "detail": f"{report_payload.get('finished_at')} vs {shared_run['finished_at']}"},
        {"name": "computed_at_matches_finished_at",
         "ok": mapping["report_to_shared_run"]["primary_metric_computed_at_equals_report_finished"],
         "detail": f"{shared_run_metric_computed} vs {report_payload.get('finished_at')}"},
        {"name": "adapter_matches", "ok": identification["adapter"]["matches"],
         "detail": f"{report_scope.get('adapter_id')} / {shared_run['adapter_code']}"},
        {"name": "track_matches", "ok": identification["track"]["matches"],
         "detail": f"{report_scope.get('track')} / {primary_scope.get('track')}"},
        {"name": "dataset_version_matches", "ok": identification["dataset"]["versions_match"],
         "detail": f"{dataset_versions_report.get(dataset_id)} / {dataset_versions_shared.get(dataset_id)}"},
        {"name": "tested_system_verified_for_target", "ok": target_identity["verified_for_target"],
         "detail": target_identity["reason"]},
        {"name": "corpus_audit_report_matches_shared", "ok": corpus["stores_agree"],
         "detail": f"{report_corpus.get('snapshot')} / {shared_corpus.get('snapshot')}"},
    ]

    # ---- preview + formal gates ------------------------------------------
    preview = _preview_summary(
        review(shared_path, batch_id, rules_file, qa_path=Path(qa_path) if qa_path else None)
    )
    anchor = assess_formal_anchor(
        shared_path, batch_id, target_id=target_id, adapter_code=adapter_id, rules_path=rules_file,
    )
    comparability: ComparabilityReport | None = None
    if target_id == "fastgpt":
        comparability = assess_fastgpt_run(
            shared_path, batch_id, qa_path=Path(qa_path) if qa_path else None, root=root_path,
        )
        allowed, _gate_report = formal_fastgpt_gate(
            shared_path, batch_id, qa_path=Path(qa_path) if qa_path else None, root=root_path,
        )
        gate_source = "openkb_eval.evolve.fastgpt_comparability.formal_fastgpt_gate"
    else:
        allowed = bool(anchor.eligible)
        gate_source = "anchor_qualification.eligible (non-fastgpt target; no FastGPT comparability gate)"
    formal_incident_eligible = bool(anchor.eligible and allowed)
    formal_blockers = _dedupe(list(anchor.reasons) + (list(comparability.reasons) if comparability else []))

    perceive_result: dict[str, Any] = {
        "source": "openkb_eval.evolve.shared_review.perceive",
        "attempted": False,
        "refused": None,
        "error_type": None,
        "error": None,
        "isolated_incident_db_created": False,
        "incident_persisted": False,
        "note": None,
    }
    if target_id == "fastgpt" and not allowed and include_perceive:
        with tempfile.TemporaryDirectory(prefix="perception-lineage-") as temp_dir:
            incident_path = Path(temp_dir) / "probe_incidents.sqlite3"
            try:
                perceive(
                    shared_path, batch_id, rules_file, incident_db=incident_path,
                    qa_path=Path(qa_path) if qa_path else None,
                )
                perceive_result.update({
                    "attempted": True, "refused": False,
                    "note": "formal perceive unexpectedly proceeded inside an isolated temp dir; not a business store write",
                })
            except Exception as exc:  # noqa: BLE001 - the refusal is the expected, recorded outcome
                perceive_result.update({
                    "attempted": True, "refused": True,
                    "error_type": type(exc).__name__, "error": str(exc),
                })
            perceive_result["isolated_incident_db_created"] = incident_path.exists()
    elif formal_incident_eligible:
        perceive_result["note"] = (
            "probe is read-only: anchor eligible and gate allowed, but formal perceive is NOT invoked; "
            "no Incident is persisted by this probe"
        )
    elif target_id != "fastgpt":
        perceive_result["note"] = "non-fastgpt target: probe does not invoke perceive; formal eligibility uses anchor only"

    signals, rule_summary = _build_signals(
        points=anchor_points, ruleset=rules, preview=preview, anchor=anchor,
        comparability=comparability, target_identity=target_identity, corpus=corpus,
        version_audit=audit_dict, primary_metric=primary_metric,
        report_metric_views=report_metric_views,
    )

    matched = [r for r in preview.get("rule_results") or [] if isinstance(r, Mapping) and r.get("matched")]
    matched_metrics = [str(r.get("metric_id")) for r in matched]
    preview_outcome = preview.get("outcome")
    if formal_incident_eligible:
        finding = "formal_incident_eligible" if matched else "no_incident_rule_not_matched"
    elif matched:
        finding = "rule_threshold_matched_but_formal_gate_blocked"
    elif preview_outcome in {"INSUFFICIENT_SAMPLE", "RESULT_NOT_READY", "COMPARISON_INVALID", "RULE_CONFIG_ERROR"}:
        finding = "not_evaluated_or_insufficient"
    else:
        finding = "no_incident_rule_not_matched"

    if not matched:
        incident_reason = str(preview.get("reason") or "规则预演未命中，不建单。")
    elif formal_incident_eligible:
        incident_reason = (
            f"规则预演命中 {len(matched)} 条（{', '.join(matched_metrics)}），且 anchor eligible + formal gate allowed；"
            "本探针只读，未调用正式 perceive，未落库 Incident。"
        )
    else:
        refusal = perceive_result.get("error") if perceive_result.get("refused") else None
        blocker_text = "；".join(formal_blockers[:6]) if formal_blockers else "正式入口条件未满足"
        incident_reason = (
            f"规则预演命中 {len(matched)} 条（{', '.join(matched_metrics)}），但正式入口未建单："
            + (str(refusal) if refusal else blocker_text)
            + "；未写入 Incident 存储。"
        )
    formal_entry = {
        "anchor_qualification": _trim_anchor(anchor),
        "comparability": _trim_comparability(comparability) if comparability is not None else None,
        "gate_source": gate_source,
        "gate_allowed": bool(allowed),
        "formal_incident_eligible": formal_incident_eligible,
        "blockers": formal_blockers,
        "perceive_attempt": perceive_result,
        "note": (
            "shared_review.perceive 仅强制 FastGPT comparability gate；正式装配 real_data 还要求 "
            "anchor qualification eligible。本探针同时记录两者；本次数据两者结论一致（均不允许）。"
            if target_id == "fastgpt" else
            "非 FastGPT 目标：不应用 FastGPT comparability gate；正式资格按 anchor eligible 记录。"
        ),
    }
    incident = None
    verdict = {
        "finding": finding,
        "preview_outcome": preview_outcome,
        "preview_matches_rules": bool(matched),
        "matched_metrics": matched_metrics,
        "preview_would_be_incident": preview.get("would_be_incident"),
        "incident_persisted": False,
        "formal_incident_eligible": formal_incident_eligible,
        "incident": incident,
        "incident_reason": incident_reason,
        "note": (
            "该批次的原始记录值低于目标线/规则阈值，但这只是 preview 命中；不是已确认的正式 Incident，"
            "也不是同快照周环比下滑或收益结论。"
            if matched and not formal_incident_eligible else
            "仅按当前生效规则与正式入口如实记录；本探针不修改规则、阈值、期望快照或历史记录。"
        ),
    }

    # ---- inventory --------------------------------------------------------
    present_metrics = sorted({point.metric_id for point in anchor_points})
    status_counts = dict(Counter(point.status for point in anchor_points))
    source_counts = dict(Counter(point.source_status or "unknown" for point in anchor_points))
    report_status_counts = dict(Counter(
        str(item.get("status")) for item in report_payload.get("results") or []
        if isinstance(item, Mapping) and item.get("status") is not None
    ))
    non_measurable = []
    for point in anchor_points:
        if point.status == "MEASURABLE" and not point.comparison_issue:
            continue
        non_measurable.append({
            "metric_id": point.metric_id,
            "scope_key": point.scope_key,
            "status": point.status,
            "source_status": point.source_status,
            "reason": point.reason,
            "comparison_issue": point.comparison_issue,
            "valid_count": point.sample.get("valid_count"),
            "sample_eligible": point.sample_eligible,
            "reportable": point.reportable,
            "rule_covered": point.metric_id in rule_summary["covered_metrics"],
        })
    inventory = {
        "scope_count": len(anchor_points),
        "shared_point_status_counts": status_counts,
        "shared_source_status_counts": source_counts,
        "report_result_status_counts": report_status_counts,
        "rule_covered_metrics": rule_summary["covered_metrics"],
        "rule_uncovered_metrics": sorted(set(present_metrics) - set(rule_summary["covered_metrics"])),
        "rule_covered_metric_status": {
            metric_id: [
                {"status": p.status, "source_status": p.source_status, "reason": p.reason,
                 "valid_count": p.sample.get("valid_count"), "sample_eligible": p.sample_eligible}
                for p in by_metric_points.get(metric_id, [])
            ] for metric_id in rule_summary["covered_metrics"]
        },
        "non_measurable_points": non_measurable,
        "failed_metrics": sorted({p.metric_id for p in anchor_points if p.source_status == "failed"}),
    }

    # ---- checks -----------------------------------------------------------
    checks = list(mapping_checks)
    for metric_id, comparison in consistency.items():
        checks.append({
            "name": f"report_shared_metric_consistency:{metric_id}",
            "ok": comparison["ok"],
            "detail": "mismatches=" + (",".join(comparison["mismatches"]) if comparison["mismatches"] else "none"),
        })
    for metric_id, lookup in evidence_lookups.items():
        checks.append({
            "name": f"evidence_resolvable:{metric_id}",
            "ok": bool(lookup["evidence_refs"]["all_resolvable"] and lookup["scoring_evidence_refs"]["all_resolvable"]),
            "detail": (
                f"refs {lookup['evidence_refs']['report_batch_found']}/{lookup['evidence_refs']['count']} report, "
                f"{lookup['evidence_refs']['shared_run_found']}/{lookup['evidence_refs']['count']} shared"
            ),
        })
    checks.append({
        "name": "corpus_snapshot_matches_expected_formal",
        "ok": bool(corpus.get("matches_expected_formal_snapshot")),
        "detail": (
            f"observed={observed_snapshot.get('corpus') if observed_snapshot else None}, "
            f"expected={corpus_relation['expected']['corpus']}, relation={corpus_relation['relation']}"
        ),
    })

    # ---- target version observed -----------------------------------------
    provenance_versions = {
        key: ((shared_metric_views.get(primary_metric) or {}).get("provenance") or {}).get(key)
        for key in ("probe_version", "scoring_version", "registry_version", "trigger_level",
                    "wire_contract_version", "execution_profile", "material_origin")
    }
    target_version_observed = {
        "fastgpt_effective_version": (
            (audit_dict or {}).get("target_version") if target_id == "fastgpt" else None
        ),
        "report_store": {
            "target_version_fields_present": report_version_fields,
            "capability": report_payload.get("capability"),
            "scope_tested_system": report_scope.get("tested_system"),
            "observed_versions": {
                "probe_version": ((report_payload.get("capability") or {}).get("probe_version")
                                  if isinstance(report_payload.get("capability"), Mapping) else None),
                **provenance_versions,
            },
            "note": "report_store 批次 payload/scope/results/capability 未记录 FastGPT 生效版本/build/git。",
        },
        "shared_db": {
            "run_pk": run_pk,
            "run_columns": ["run_code", "adapter_code_snapshot", "level", "status", "started_at", "finished_at"],
            "target_version_column_present": False,
            "observed_versions": provenance_versions,
            "note": "共享库 run 表无目标系统版本列；scope provenance 仅记录 probe/scoring/registry/wire 等口径版本。",
        },
        "formal_version_comparison": (audit_dict or {}).get("comparison"),
    }

    primary_metric_block = {
        "metric_id": primary_metric,
        "report": report_primary,
        "shared": shared_metric_views.get(primary_metric),
        "consistency": consistency.get(primary_metric),
        "evidence_lookup": evidence_lookups.get(primary_metric),
    }

    attribution = _attribute_same_value(
        value=report_primary.get("value"), batch_id=batch_id, value_index=value_index,
    )

    return {
        "schema": SCHEMA,
        "batch_id": batch_id,
        "report_run_id": report_run_id,
        "target_id": target_id,
        "adapter_id": adapter_id,
        "track": track,
        "dataset_id": dataset_id,
        "dataset_version": report_primary.get("dataset_versions", {}).get(dataset_id),
        "primary_metric": primary_metric,
        "record_grade": {
            "record_kind": report_primary.get("record_kind"),
            "source_status": report_primary.get("status"),
            "reportable": (report_primary.get("qualification") or {}).get("reportable"),
            "qualification_reason": (report_primary.get("qualification") or {}).get("reason"),
            "sample_eligible_by_sample_size": (report_primary.get("presentation") or {}).get(
                "eligible_by_sample_size"
            ),
            "coverage_complete": (report_primary.get("coverage") or {}).get("complete"),
            "shared_point_status": (shared_metric_views.get(primary_metric) or {}).get("shared_point_status"),
            "shared_point_reason": (shared_metric_views.get(primary_metric) or {}).get("shared_point_reason"),
            "comparison_issue": (shared_metric_views.get(primary_metric) or {}).get("comparison_issue"),
        },
        "report_store": {
            "batch_id": batch_id,
            "task_id": report_task_id,
            "run_id": report_run_id,
            "batch_status": report_payload.get("status"),
            "started_at": report_payload.get("started_at"),
            "finished_at": report_payload.get("finished_at"),
            "scope": dict(report_scope),
            "diagnostic_id": report_payload.get("diagnostic_id"),
            "capability": report_payload.get("capability"),
            "capability_error": report_payload.get("capability_error"),
            "evidence_count": len(report_payload.get("evidence") or []),
            "evidence_probe_counts": report_evidence_probe_counts,
            "task_registry_note": report_task_note,
            "raw_paths": {
                "batch": f"report_store.db::eval_batches[batch_id={batch_id}]",
                "run_mapping": f"report_store.db::eval_batch_runs[batch_id={batch_id}]",
                "evidence": f"report_store.db::eval_batches[batch_id={batch_id}].payload.evidence[]",
                "eval_evidence": "report_store.db::eval_evidence[evidence_id=<ref>]",
            },
        },
        "shared_input": {
            **shared_run,
            "evidence_count": sum(shared_evidence_counts.values()),
            "evidence_type_counts": shared_evidence_counts,
            "run_datasets": run_datasets,
            "raw_paths": {
                "run": f"shared_v13.sqlite3::run[run_code={batch_id}]",
                "run_metric": f"shared_v13.sqlite3::run_metric[run_id={run_pk}]",
                "run_dataset": f"shared_v13.sqlite3::run_dataset[run_id={run_pk}]",
                "evidence": f"shared_v13.sqlite3::evidence[related_run_id={run_pk}]",
            },
        },
        "mapping": mapping,
        "identification": identification,
        "metric": primary_metric_block,
        "metrics": {metric_id: {
            "report": report_metric_views.get(metric_id),
            "shared": shared_metric_views.get(metric_id),
            "consistency": consistency.get(metric_id),
            "evidence_lookup": evidence_lookups.get(metric_id),
        } for metric_id in metric_ids},
        "perception": {
            "preview": preview,
            "rules": rule_summary,
            "formal_entry": formal_entry,
            "verdict": verdict,
            "signals": signals,
            "inventory": inventory,
        },
        "incident": incident,
        "incident_reason": incident_reason,
        "attribution": attribution,
        "version_provenance": {
            "per_batch_observed": target_version_observed,
            "retest_config_audit": audit_dict,
        },
        "checks": checks,
        "checks_all_ok": all(item["ok"] for item in checks),
        "missing_report_metrics": missing_report_metrics,
        "caveats": [
            "只读核对：sqlite mode=ro + PRAGMA query_only；未写入 report_store/shared DB、未调用远端写入/inject。",
            "preview 使用 shared_review.review（ctx.is_mock=True，incident_persisted=False）；preview 的 would_be_incident 不是已落库 Incident。",
            "正式入口判定同时记录 anchor qualification 与 FastGPT comparability gate；结论以两者及实际 perceive 拒绝为准。",
            "同值候选仅按 report_store 记录并列（四舍五入 4 位）；不据此认定 A 重算、提升或收益。",
            "语料期望/门禁只读复用现有代码常量；本探针不修改期望、阈值、能力或历史记录。",
        ],
    }


# ---------------------------------------------------------------------------
# Four-phase corpus reference
# ---------------------------------------------------------------------------


def audit_corpus_phases(
    *, report_store: str | Path, shared_db: str | Path,
    root: str | Path | None = None, rules_path: str | Path | None = None,
    batch_ids: Sequence[str] = PHASE_BATCHES,
    target_id: str = "fastgpt", adapter_id: str = "fg_whitebox",
) -> dict[str, Any]:
    """Map the four controlled-growth PUBLIC batches to snapshots and RUNs.

    These are historical/controlled-growth reference rows, not current target
    measurements.  The fourth period (``aa319...``) carries the frozen snapshot
    expected by the current formal gates; earlier periods are old snapshots.
    """
    root_path = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[3]
    report_path, shared_path = Path(report_store), Path(shared_db)
    rules_file = Path(rules_path) if rules_path is not None else (
        root_path / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"
    )
    rows: list[dict[str, Any]] = []
    with _read_only(report_path) as report_db:
        for index, batch_id in enumerate(batch_ids, start=1):
            report_batch = _load_report_batch(report_db, batch_id)
            payload = report_batch["payload"]
            scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
            report_corpus = _corpus_from_report_payload(payload)
            results = {
                str(item["metric_id"]): item for item in payload.get("results") or []
                if isinstance(item, Mapping) and _text(item.get("metric_id"))
            }
            # Companions share the same report RUN id (usually the PRIVATE track).
            companions: list[dict[str, Any]] = []
            if report_batch["run_id"]:
                for other in report_db.execute(
                    """
                    SELECT b.batch_id, b.payload FROM eval_batch_runs br
                    JOIN eval_batches b ON b.batch_id = br.batch_id
                    WHERE br.run_id = ? AND b.batch_id != ? ORDER BY b.batch_id
                    """,
                    (report_batch["run_id"], batch_id),
                ).fetchall():
                    other_payload = _json_object(other["payload"])
                    other_scope = other_payload.get("scope") if isinstance(other_payload.get("scope"), Mapping) else {}
                    companions.append({
                        "batch_id": str(other["batch_id"]),
                        "track": other_scope.get("track"),
                        "tested_system": other_scope.get("tested_system"),
                        "batch_status": other_payload.get("status"),
                        "result_count": len(other_payload.get("results") or []),
                        "evidence_count": len(other_payload.get("evidence") or []),
                    })
            with _read_only(shared_path) as shared_db_conn:
                shared_run = _load_shared_run(shared_db_conn, batch_id)
                shared_corpus = _shared_corpus_snapshot(shared_db_conn, shared_run["run_pk"])
                metric = _load_shared_metric(
                    shared_db_conn, shared_run["run_pk"], "recall_in_domain",
                    dataset_id="QA-D1", track="PUBLIC",
                )
            shared_scope = (metric or {}).get("scope") or {}
            observed = (
                shared_corpus.get("snapshot") if shared_corpus.get("recorded") else report_corpus.get("snapshot")
            )
            relation = classify_corpus_snapshot(observed)
            anchor = assess_formal_anchor(
                shared_path, batch_id, target_id=target_id, adapter_code=adapter_id,
                rules_path=rules_file,
            )
            comparability = assess_fastgpt_run(shared_path, batch_id, root=root_path)
            recall = results.get("recall_in_domain") or {}
            rows.append({
                "phase": index,
                "batch_id": batch_id,
                "report_run_id": report_batch["run_id"],
                "shared_run_pk": shared_run["run_pk"],
                "shared_run_level": shared_run["level"],
                "shared_run_status": shared_run["status"],
                "report_batch_status": payload.get("status"),
                "started_at": payload.get("started_at"),
                "scope_tested_system": scope.get("tested_system"),
                "shared_scope_tested_system": shared_scope.get("tested_system"),
                "track": scope.get("track"),
                "recall_in_domain": {
                    "value": recall.get("value"),
                    "value_4dp": f"{float(recall['value']):.4f}" if _number(recall.get("value")) is not None else None,
                    "valid_count": (recall.get("sample") or {}).get("valid_count"),
                    "confidence_interval": recall.get("confidence_interval"),
                    "status": recall.get("status"),
                    "target": recall.get("target"),
                },
                "corpus_snapshot": observed,
                "corpus_evidence": {
                    "report_store": report_corpus,
                    "shared_db": shared_corpus,
                    "stores_agree": bool(
                        report_corpus.get("recorded") and shared_corpus.get("recorded")
                        and (report_corpus.get("snapshot") or {}) == (shared_corpus.get("snapshot") or {})
                    ),
                },
                "relation": relation,
                "role": relation["relation"],
                "anchor_qualification": _trim_anchor(anchor),
                "comparability": _trim_comparability(comparability),
                "companion_batches_same_run": companions,
                "raw_paths": {
                    "report_batch": f"report_store.db::eval_batches[batch_id={batch_id}]",
                    "shared_run": f"shared_v13.sqlite3::run[run_code={batch_id}]",
                    "shared_metric": (
                        f"shared_v13.sqlite3::run_metric[run_id={shared_run['run_pk']}, "
                        "metric_code=recall_in_domain]"
                    ),
                },
            })
    current = [row for row in rows if row["relation"]["relation"] == "current_formal_expected_snapshot"]
    expected = rows[0]["relation"]["expected"] if rows else {}
    return {
        "schema": "openkb-eval->corpus-phase-reference-v1",
        "source": "read-only report_store + shared_v13; expected snapshot from fastgpt_comparability",
        "expected_current_formal_snapshot": expected,
        "summary": {
            "current_formal_batch_ids": [row["batch_id"] for row in current],
            "current_formal_run_ids": [row["report_run_id"] for row in current],
            "current_formal_snapshot": expected.get("corpus"),
            "historical_period_batches": [
                {"phase": row["phase"], "batch_id": row["batch_id"], "run_id": row["report_run_id"],
                 "corpus": (row["corpus_snapshot"] or {}).get("corpus"),
                 "n_docs": (row["corpus_snapshot"] or {}).get("n_docs")}
                for row in rows if row["relation"]["relation"] == "historical_controlled_growth_period"
            ],
            "note": (
                "aa319...（RUN-20261218-0012，四期第4期，T0）是当前代码期望正式快照 c639... 的锚点；"
                "4a53/ec3d/dd67 是 500/900/1300 篇的受控增长旧快照，仅历史回放/诊断。"
                "每期 PUBLIC 批次有一个同 RUN 的 PRIVATE 伴生批（report_store 同一 run_id 对应两个 batch），"
                "故不能仅凭 run_id 反查批次，需同时核对 batch_id/track。"
            ),
        },
        "phases": rows,
    }


# ---------------------------------------------------------------------------
# Probe orchestration
# ---------------------------------------------------------------------------


def probe_measurements(
    *,
    report_store: str | Path,
    shared_db: str | Path,
    rules_path: str | Path,
    retest_config: str | Path | None = None,
    base_dir: str | Path | None = None,
    qa_path: str | Path | None = None,
    batch_ids: Sequence[str] | None = None,
    target_id: str = "fastgpt",
    adapter_id: str = "fg_whitebox",
    track: str = "PUBLIC",
    dataset_id: str = "QA-D1",
    primary_metric: str = "recall_in_domain",
    metric_ids: Sequence[str] = RECALL_METRICS,
    include_phases: bool = True,
    phase_batch_ids: Sequence[str] = PHASE_BATCHES,
    include_perceive: bool = True,
) -> dict[str, Any]:
    """Run the read-only real-data probe over the requested batches."""
    root_path = Path(base_dir).resolve() if base_dir is not None else Path(__file__).resolve().parents[3]
    report_path, shared_path = Path(report_store), Path(shared_db)
    rules_file = Path(rules_path)
    for label, path in (("report_store", report_path), ("shared_db", shared_path), ("rules", rules_file)):
        if not path.is_file():
            raise LineageError(f"{label} 不存在：{path}")
    ruleset = load_ruleset(rules_file)
    selected_batches = list(batch_ids) if batch_ids else list(TARGET_BATCHES)
    audit = (
        audit_retest_config(retest_config, base_dir=root_path) if retest_config is not None else None
    )
    value_index = build_report_value_index(report_path, metric_id=primary_metric)
    lineages = [
        build_measurement_lineage(
            report_store=report_path, shared_db=shared_path, batch_id=batch_id,
            rules_path=rules_file, qa_path=qa_path, root=root_path, target_id=target_id,
            adapter_id=adapter_id, track=track, dataset_id=dataset_id,
            primary_metric=primary_metric, metric_ids=metric_ids, ruleset=ruleset,
            value_index=value_index, version_audit=audit, include_perceive=include_perceive,
        ) for batch_id in selected_batches
    ]
    phase_reference = (
        audit_corpus_phases(
            report_store=report_path, shared_db=shared_path, root=root_path,
            rules_path=rules_file, batch_ids=phase_batch_ids, target_id=target_id,
            adapter_id=adapter_id,
        ) if include_phases else None
    )
    # Relation of the configured baseline batch to the frozen snapshot.
    baseline_relation = None
    if audit is not None and phase_reference is not None:
        configured = json.loads(Path(retest_config).read_text(encoding="utf-8")).get("baseline_batch_id")
        match = next((item for item in lineages if item["batch_id"] == configured), None)
        if match is not None:
            corpus = match["identification"]["corpus"]
            baseline_relation = {
                "batch_id": configured,
                "report_run_id": match["report_run_id"],
                "observed_corpus": (corpus.get("observed") or {}).get("corpus"),
                "observed_snapshot": corpus.get("observed"),
                "current_formal_expected_snapshot": corpus.get("expected"),
                "is_current_formal_snapshot": bool(corpus.get("matches_expected_formal_snapshot")),
                "in_registered_periods": bool(corpus.get("in_registered_periods")),
                "registered_period_stage": corpus.get("period_stage"),
                "delta_vs_expected": corpus.get("delta_vs_expected"),
                "anchor_eligible": match["perception"]["formal_entry"]["anchor_qualification"]["eligible"],
                "formal_incident_eligible": match["perception"]["formal_entry"]["formal_incident_eligible"],
                "can_serve_as_current_formal_pretest": bool(
                    corpus.get("matches_expected_formal_snapshot")
                    and match["perception"]["formal_entry"]["anchor_qualification"]["eligible"]
                    and (audit.target_version.get("status") == "observed")
                ),
                "reason": (
                    "baseline 记录的语料快照不是当前冻结正式快照，且目标真实版本不可得；"
                    "现有门禁下不能直接作为当前正式前测/基线与正式复测比较。"
                ),
            }
            phase_reference["baseline_config_relation"] = baseline_relation

    summary = {
        "batch_count": len(lineages),
        "incident_persisted_count": sum(
            1 for item in lineages if item["perception"]["verdict"]["incident_persisted"]
        ),
        "formal_incident_eligible_batches": [
            item["batch_id"] for item in lineages
            if item["perception"]["verdict"]["formal_incident_eligible"]
        ],
        "preview_rule_matched_batches": [
            item["batch_id"] for item in lineages
            if item["perception"]["verdict"]["preview_matches_rules"]
        ],
        "findings": {item["batch_id"]: item["perception"]["verdict"]["finding"] for item in lineages},
        "target_identity_verified": {
            item["batch_id"]: item["identification"]["target"]["verified_for_target"] for item in lineages
        },
        "all_checks_ok": all(item["checks_all_ok"] for item in lineages),
    }
    return {
        "schema": PROBE_SCHEMA,
        "lineage_schema": SCHEMA,
        "inputs": {
            "report_store": str(report_path.resolve()),
            "shared_db": str(shared_path.resolve()),
            "rules_path": str(rules_file.resolve()),
            "qa_path": str(Path(qa_path).resolve()) if qa_path is not None else None,
            "retest_config": str(Path(retest_config).resolve()) if retest_config is not None else None,
            "base_dir": str(root_path),
            "target_id": target_id,
            "adapter_id": adapter_id,
            "track": track,
            "dataset_id": dataset_id,
            "primary_metric": primary_metric,
            "metric_ids": list(metric_ids),
            "batch_ids": selected_batches,
        },
        "caveats": [
            "只读：两个 SQLite 均以 mode=ro 打开并 PRAGMA query_only；未写入数据库、未调用远端写入/inject、未产生模型费用。",
            "preview 来自 shared_review.review（is_mock=True，incident_persisted=False）；would_be_incident 仅为规则预演。",
            "正式入口：anchor qualification + FastGPT comparability gate；perceive 仅在 gate 拒绝时被调用以记录拒绝原因，未落库。",
            "同值批次仅按 report_store 记录并列，不构成 A 重算、提升或收益证据；未取得 A 侧运行索引。",
            "本探针不修改规则、阈值、期望快照、能力或历史记录；online/live audit 证据另存，不由此探针联网获取。",
            "目标真实版本不可得时（FastGPT），版本比较/收益判定不可用；详见 version_provenance。",
        ],
        "version_provenance": audit.to_dict() if audit is not None else None,
        "batches": lineages,
        "phase_reference": phase_reference,
        "summary": summary,
    }


__all__ = [
    "LineageError",
    "PHASE_BATCHES",
    "PROBE_SCHEMA",
    "RECALL_METRICS",
    "SCHEMA",
    "TARGET_BATCHES",
    "audit_corpus_phases",
    "build_measurement_lineage",
    "build_report_value_index",
    "classify_corpus_snapshot",
    "probe_measurements",
    "resolve_target_identity",
]
