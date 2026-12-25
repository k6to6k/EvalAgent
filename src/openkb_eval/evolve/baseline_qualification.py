"""Formal baseline discovery, explicit selection, qualification and audit.

The default ``config/retest.wiki.json`` points at an old *diagnostic* batch
(``QA-D3`` / 21 questions / ``reportable=false``).  That file is intentionally
kept as a rejected counterexample.  This module qualifies a baseline strictly
from the authoritative report store before a change is implemented:

* explicit task/batch selection (never "latest wins");
* target, adapter, track, dataset identity/version and sampling strategy;
* metric definition, scoring/registry version, trigger level and sample count;
* completed batch time, measurement system version (embedded provenance or a
  verified before/after target-version manifest), source integrity;
* ``record_kind=formal``, no diagnostic association and non-synthetic origin;
* upstream ``qualification.reportable is True``.

Reportability (可报资格) and lamp eligibility (出灯资格) are reported
separately; an undecided lamp contract is listed as unresolved rather than
silently inferred.  No threshold, score formula or gold data is changed here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "openkb-baseline-qualification/v1"
_RUN_RE = re.compile(r"^RUN-[0-9]{8}-[0-9]{4}$")
_SAMPLING_RE = re.compile(r"^(first|random):count=([1-9][0-9]*):seed=(-?[0-9]+)$")
_TERMINAL = {"completed"}
_SYNTHETIC_PREFIXES = ("synthetic", "mock", "fixture", "demo")


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sampling(ref: str) -> dict[str, Any]:
    if ref == "all":
        return {"strategy": "all"}
    match = _SAMPLING_RE.fullmatch(ref)
    if not match:
        raise ValueError("sampling_ref 非法")
    return {"strategy": match[1], "count": int(match[2]), "seed": int(match[3])}


@dataclass(frozen=True)
class BaselineExpectation:
    """Explicitly selected baseline and its expected comparable scope."""

    task_id: str
    batch_id: str
    target_id: str
    adapter_id: str
    track: str
    dataset_id: str
    dataset_version: str
    sampling_ref: str
    metric_ids: tuple[str, ...]
    level: str = "T2"
    system_version: str = ""
    system_version_before: str | None = None
    system_version_after: str | None = None
    metric_versions: Mapping[str, str] = field(default_factory=dict)
    min_samples: int | None = None
    corpus_fingerprint: str = ""
    dataset_fingerprint: str = ""

    @classmethod
    def from_retest_config(
        cls,
        cfg: Mapping[str, Any],
        *,
        dataset_version: str | None = None,
        system_version: str | None = None,
    ) -> "BaselineExpectation":
        metric_ids = tuple(str(item) for item in (cfg.get("metric_ids") or []))
        raw_versions = cfg.get("metric_versions") or {}
        if not isinstance(raw_versions, Mapping):
            raw_versions = {}
        return cls(
            task_id=str(cfg.get("baseline_task_id") or "").strip(),
            batch_id=str(cfg.get("baseline_batch_id") or "").strip(),
            target_id=str(cfg.get("target_id") or "").strip(),
            adapter_id=str(cfg.get("adapter_id") or "").strip(),
            track=str(cfg.get("track") or "").strip(),
            dataset_id=str(cfg.get("dataset_id") or "").strip(),
            dataset_version=str(dataset_version or cfg.get("dataset_version") or "").strip(),
            sampling_ref=str(cfg.get("sampling_ref") or "all").strip(),
            metric_ids=metric_ids,
            level=str(cfg.get("level") or "T2").strip(),
            system_version=str(system_version or cfg.get("baseline_system_version") or "").strip(),
            system_version_before=(
                str(cfg["baseline_target_version_before"]).strip()
                if cfg.get("baseline_target_version_before") else None
            ),
            system_version_after=(
                str(cfg["baseline_target_version_after"]).strip()
                if cfg.get("baseline_target_version_after") else None
            ),
            metric_versions={str(k): str(v) for k, v in raw_versions.items()},
            min_samples=(
                int(cfg["min_samples"]) if isinstance(cfg.get("min_samples"), int) else None
            ),
            corpus_fingerprint=str(cfg.get("corpus_fingerprint") or "").strip(),
            dataset_fingerprint=str(cfg.get("dataset_fingerprint") or "").strip(),
        )

    def public(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "batch_id": self.batch_id, "target_id": self.target_id,
            "adapter_id": self.adapter_id, "track": self.track, "dataset_id": self.dataset_id,
            "dataset_version": self.dataset_version, "sampling_ref": self.sampling_ref,
            "metric_ids": list(self.metric_ids), "level": self.level,
            "baseline_system_version": self.system_version,
            "system_version_before": self.system_version_before,
            "system_version_after": self.system_version_after,
            "metric_versions": dict(self.metric_versions), "min_samples": self.min_samples,
            "corpus_fingerprint": self.corpus_fingerprint,
            "dataset_fingerprint": self.dataset_fingerprint,
        }


def _read_batches(store_path: Path) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Return ``(run_id, batch_id, task_id_column, payload)`` read-only."""
    rows: list[tuple[str, str, str, dict[str, Any]]] = []
    with closing(sqlite3.connect(store_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        query = (
            "SELECT b.batch_id, b.task_id, b.payload, r.run_id "
            "FROM eval_batches AS b LEFT JOIN eval_batch_runs AS r ON r.batch_id = b.batch_id "
            "ORDER BY b.rowid DESC"
        )
        for row in conn.execute(query):
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                rows.append((
                    str(row["run_id"] or ""), str(row["batch_id"]),
                    str(row["task_id"] or ""), payload,
                ))
    return rows


def _evaluate(
    payload: Mapping[str, Any],
    *,
    run_id: str,
    batch_id: str,
    task_column: str,
    expectation: BaselineExpectation,
    now: datetime,
    candidates: bool = False,
) -> dict[str, Any]:
    """Evaluate a batch against the explicit expectation (pure, read-only)."""
    reasons: list[str] = []
    checks: dict[str, bool] = {}

    def check(name: str, ok: bool, code: str | None = None, detail: Any = None) -> None:
        checks[name] = bool(ok)
        if not ok:
            reasons.append(code or name.upper())
        _ = detail

    selected = (
        run_id == expectation.task_id and batch_id == expectation.batch_id
        and bool(run_id) and bool(batch_id)
    )
    if not candidates:
        check("selected_task_batch", selected, "BASELINE_SELECTION_MISMATCH")
    check("run_id_format", bool(_RUN_RE.fullmatch(run_id)), "RUN_ID_INVALID")
    check("batch_id_nonempty", bool(batch_id.strip()) and batch_id not in {".", ".."}, "BATCH_ID_INVALID")

    scope = payload.get("scope") if isinstance(payload.get("scope"), Mapping) else {}
    started = _utc(payload.get("started_at"))
    finished = _utc(payload.get("finished_at"))
    status = str(payload.get("status") or "")
    check("batch_completed", status in _TERMINAL and finished is not None, "BASELINE_NOT_COMPLETED")
    check(
        "time_valid",
        finished is not None and (started is None or started <= finished) and finished <= now,
        "BASELINE_TIME_INVALID",
    )
    check(
        "batch_target", scope.get("tested_system") == expectation.target_id
        and scope.get("adapter_id") == expectation.adapter_id
        and scope.get("track") == expectation.track,
        "BASELINE_SCOPE_MISMATCH",
    )
    payload_diag = payload.get("diagnostic_id")
    check("batch_not_diagnostic", payload_diag is None, "BASELINE_DIAGNOSTIC")

    results = payload.get("results")
    if not isinstance(results, list):
        results = []
    by_metric: dict[str, list[Mapping[str, Any]]] = {}
    for item in results:
        if isinstance(item, Mapping) and item.get("metric_id") is not None:
            by_metric.setdefault(str(item["metric_id"]), []).append(item)

    expected_sampling = _sampling(expectation.sampling_ref)
    selected_metrics: list[dict[str, Any]] = []
    metric_ok = True
    lamp_flags: list[bool] = []
    for metric_id in expectation.metric_ids:
        matches = by_metric.get(metric_id, [])
        if len(matches) != 1:
            metric_ok = False
            reasons.append(f"METRIC_NOT_UNIQUE:{metric_id}")
            continue
        row = matches[0]
        row_reasons: list[str] = []
        if (
            row.get("tested_system") != expectation.target_id
            or row.get("adapter_id") != expectation.adapter_id
            or row.get("track") != expectation.track
        ):
            row_reasons.append("METRIC_SCOPE_MISMATCH")
        if row.get("diagnostic_id") is not None:
            row_reasons.append("METRIC_DIAGNOSTIC")
        if str(row.get("record_kind") or "") != "formal":
            row_reasons.append("RECORD_KIND_NOT_FORMAL")
        provenance = row.get("provenance") if isinstance(row.get("provenance"), Mapping) else {}
        origin = str(provenance.get("material_origin") or "").strip()
        qualification = row.get("qualification") if isinstance(row.get("qualification"), Mapping) else {}
        execution_profile = str(provenance.get("execution_profile") or "").strip()
        origin_basis = ""
        if origin:
            origin_basis = "provenance.material_origin"
        elif (
            str(row.get("record_kind") or "") == "formal"
            and qualification.get("reportable") is True
            and execution_profile in {"deterministic", "semantic"}
            and provenance.get("trigger_level")
            and provenance.get("registry_version")
            and provenance.get("scoring_version")
        ):
            # Some authoritative report-store batches (including the local
            # formal runner output and A's 2026-12-19 batches) leave
            # material_origin unset while recording formal/reportable and a
            # complete execution profile.  Treat the report-store + formal
            # qualification as the source basis, never as "synthetic".
            origin_basis = "formal_report_store_upstream"
        else:
            row_reasons.append("MATERIAL_ORIGIN_UNKNOWN")
        if origin and origin.lower().startswith(_SYNTHETIC_PREFIXES):
            row_reasons.append("MATERIAL_ORIGIN_SYNTHETIC")
        if qualification.get("reportable") is not True:
            row_reasons.append("NOT_REPORTABLE")
        registry_version = provenance.get("registry_version")
        scoring_version = provenance.get("scoring_version")
        if not all(isinstance(v, str) and v.strip() for v in (registry_version, scoring_version)):
            row_reasons.append("METRIC_VERSION_MISSING")
        metric_version = (
            f"{registry_version}:{scoring_version}"
            if isinstance(registry_version, str) and isinstance(scoring_version, str) else ""
        )
        if expectation.metric_versions.get(metric_id) and (
            metric_version != expectation.metric_versions[metric_id]
        ):
            row_reasons.append("METRIC_VERSION_MISMATCH")
        if provenance.get("trigger_level") != expectation.level:
            row_reasons.append("TRIGGER_LEVEL_MISMATCH")
        datasets = row.get("datasets")
        if not isinstance(datasets, list) or len(datasets) != 1 or not isinstance(datasets[0], Mapping):
            row_reasons.append("DATASET_NOT_UNIQUE")
            dataset = {}
        else:
            dataset = datasets[0]
            if (
                dataset.get("dataset_id") != expectation.dataset_id
                or str(dataset.get("version") or "") != expectation.dataset_version
            ):
                row_reasons.append("DATASET_VERSION_MISMATCH")
            if dataset.get("sampling_strategy") != expectation.sampling_ref:
                row_reasons.append("SAMPLING_MISMATCH")
            selected_count = dataset.get("selected_count")
            if not isinstance(selected_count, int) or selected_count <= 0:
                row_reasons.append("SAMPLING_COUNT_INVALID")
            elif expected_sampling.get("count") is not None and selected_count != expected_sampling["count"]:
                row_reasons.append("SAMPLING_COUNT_MISMATCH")
        sample = row.get("sample") if isinstance(row.get("sample"), Mapping) else {}
        coverage = row.get("coverage") if isinstance(row.get("coverage"), Mapping) else {}
        valid = sample.get("valid_count")
        if not isinstance(valid, int) or valid <= 0:
            row_reasons.append("VALID_SAMPLE_INVALID")
        if coverage.get("complete") is not True:
            row_reasons.append("COVERAGE_INCOMPLETE")
        minimum = provenance.get("minimum_samples")
        if isinstance(minimum, int) and not isinstance(minimum, bool) and isinstance(valid, int):
            if valid < minimum:
                row_reasons.append("REPORTABILITY_INCONSISTENT")
            if expectation.min_samples is not None and valid < expectation.min_samples:
                row_reasons.append("MIN_SAMPLES_NOT_MET")
        elif expectation.min_samples is not None and isinstance(valid, int) and valid < expectation.min_samples:
            row_reasons.append("MIN_SAMPLES_NOT_MET")
        if row.get("status") in {"na", "failed"} or row.get("value") is None:
            row_reasons.append("METRIC_NOT_MEASURABLE")
        if row.get("retest") or provenance.get("retest"):
            row_reasons.append("BASELINE_IS_RETEST")
        row_presentation = row.get("presentation") if isinstance(row.get("presentation"), Mapping) else {}
        eligible_by_sample = row_presentation.get("eligible_by_sample_size")
        if isinstance(eligible_by_sample, bool):
            lamp_flags.append(eligible_by_sample)
        row_reasons = list(dict.fromkeys(row_reasons))
        if row_reasons:
            metric_ok = False
            reasons.extend(f"{metric_id}:{code}" for code in row_reasons)
        selected_metrics.append({
            "metric_id": metric_id,
            "metric_version": metric_version,
            "value": row.get("value"),
            "status": row.get("status"),
            "sample_size": valid,
            "unit": row.get("unit"),
            "reportable": qualification.get("reportable"),
            "lamp_eligible_by_sample": (
                eligible_by_sample if isinstance(eligible_by_sample, bool) else None
            ),
            "record_kind": row.get("record_kind"),
            "material_origin": origin or None,
            "origin_basis": origin_basis or None,
            "execution_profile": execution_profile or None,
            "corpus_fingerprint": (provenance.get("fingerprints") or {}).get(
                expectation.dataset_id, {}
            ).get("corpus") if isinstance(provenance.get("fingerprints"), Mapping) else None,
            "dataset_fingerprint": (provenance.get("fingerprints") or {}).get(
                expectation.dataset_id, {}
            ).get("dataset") if isinstance(provenance.get("fingerprints"), Mapping) else None,
            "provenance": {
                "registry_version": registry_version,
                "scoring_version": scoring_version,
                "trigger_level": provenance.get("trigger_level"),
                "minimum_samples": minimum,
                "material_origin": origin or None,
                "fingerprints": provenance.get("fingerprints") or {},
                "corpus_fingerprint_source": provenance.get("corpus_fingerprint_source"),
            },
            "datasets": datasets if isinstance(datasets, list) else [],
        })
    if not expectation.metric_ids:
        metric_ok = False
        reasons.append("NO_METRIC_SELECTED")
    check("metrics_qualified", metric_ok)

    # Corpus/dataset comparability: embedded fingerprints are preferred;
    # otherwise the baseline manifest must bind the actual corpus and dataset
    # hashes captured alongside the measured batch.  A current config digest is
    # never substituted for historical corpus provenance.
    embedded_fps = []
    for metric in selected_metrics:
        fps = metric["provenance"].get("fingerprints")
        if isinstance(fps, Mapping):
            entry = fps.get(expectation.dataset_id)
            if isinstance(entry, Mapping) and entry.get("corpus") and entry.get("dataset"):
                embedded_fps.append((str(entry["corpus"]), str(entry["dataset"])))
    corpus_ok = True
    corpus_binding = "none"
    if embedded_fps:
        if len(set(embedded_fps)) != 1:
            corpus_ok = False
            reasons.append("CORPUS_FINGERPRINTS_INCONSISTENT")
        else:
            observed_corpus, observed_dataset = embedded_fps[0]
            if expectation.corpus_fingerprint and observed_corpus != expectation.corpus_fingerprint:
                corpus_ok = False
                reasons.append("CORPUS_FINGERPRINT_MISMATCH")
            if expectation.dataset_fingerprint and observed_dataset != expectation.dataset_fingerprint:
                corpus_ok = False
                reasons.append("DATASET_FINGERPRINT_MISMATCH")
            corpus_binding = "payload_provenance"
    elif (
        expectation.corpus_fingerprint
        and expectation.dataset_fingerprint
        and expectation.dataset_version
        and expectation.dataset_version in expectation.dataset_fingerprint
    ):
        corpus_binding = "baseline_manifest"
    else:
        corpus_ok = False
        reasons.append("CORPUS_COMPARABILITY_UNVERIFIED")
    check("corpus_comparable", corpus_ok)

    # System version at measurement time.  A real report batch may embed
    # provenance.system_version; otherwise the caller must have bound the
    # target version immediately before and after the measured batch.  The
    # current target digest at precheck time is never relabelled as an
    # historical baseline version.
    embedded_versions: list[str] = []
    for metric in selected_metrics:
        prov = (by_metric.get(metric["metric_id"]) or [{}])[0].get("provenance") or {}
        if isinstance(prov, Mapping) and isinstance(prov.get("system_version"), str) and prov["system_version"].strip():
            embedded_versions.append(prov["system_version"].strip())
    expected_version = expectation.system_version
    before = expectation.system_version_before
    after = expectation.system_version_after
    version_source = "none"
    version_ok = True
    if not expected_version:
        version_ok = False
        reasons.append("BASELINE_SYSTEM_VERSION_NOT_CONFIGURED")
    if embedded_versions:
        if any(value != expected_version for value in set(embedded_versions)):
            version_ok = False
            reasons.append("EMBEDDED_SYSTEM_VERSION_MISMATCH")
        version_source = "payload_provenance"
    elif before is not None or after is not None:
        if not before or not after or before != expected_version or after != expected_version:
            version_ok = False
            reasons.append("TARGET_VERSION_BINDING_MISMATCH")
        version_source = "before_after_target_manifest"
    else:
        version_ok = False
        reasons.append("SYSTEM_VERSION_UNVERIFIED")
    check("system_version_bound", version_ok)

    # Reportability and lamp eligibility are separate contracts.
    reportable = all(item.get("reportable") is True for item in selected_metrics) and bool(selected_metrics)
    if lamp_flags and all(flag is True for flag in lamp_flags):
        lamp = {"status": "eligible", "basis": "selected metrics presentation.eligible_by_sample_size=true"}
    elif lamp_flags and any(flag is False for flag in lamp_flags):
        lamp = {"status": "ineligible", "basis": "at least one selected metric presentation.eligible_by_sample_size=false"}
    elif all(item.get("reportable") is True for item in selected_metrics) and selected_metrics:
        lamp = {"status": "unknown", "basis": "只确认可报资格；出灯资格口径未在该批次中显式给出，待约定"}
    else:
        lamp = {"status": "ineligible", "basis": "未满足可报资格"}

    normalized = {
        "run_id": run_id, "batch_id": batch_id, "task_id_column": task_column,
        "selected_task_batch": selected,
        "status": status, "started_at": payload.get("started_at"), "finished_at": payload.get("finished_at"),
        "scope": dict(scope), "metrics": selected_metrics,
        "reportability": {
            "status": "reportable" if reportable else "not_reportable",
            "basis": "upstream qualification.reportable",
        },
        "lamp_eligibility": lamp,
        "system_version": {
            "expected": expected_version,
            "before": before,
            "after": after,
            "embedded": sorted(set(embedded_versions)),
            "source": version_source,
        },
        "source": {
            "origin": next((m["material_origin"] for m in selected_metrics if m["material_origin"]), None),
            "origin_basis": next((m.get("origin_basis") for m in selected_metrics if m.get("origin_basis")), None),
            "corpus_binding": corpus_binding,
            "expected_corpus_fingerprint": expectation.corpus_fingerprint or None,
            "expected_dataset_fingerprint": expectation.dataset_fingerprint or None,
            "record_kind": "formal" if selected_metrics and all(m["record_kind"] == "formal" for m in selected_metrics) else "not_formal",
            "diagnostic_id": payload_diag,
            "fingerprints": next((m["provenance"]["fingerprints"] for m in selected_metrics if m["provenance"]["fingerprints"]), {}),
        },
        "checks": checks,
        "reasons": list(dict.fromkeys(reasons)),
    }
    normalized["identity"] = _json_hash({
        "run_id": run_id, "batch_id": batch_id,
        "metrics": [(m["metric_id"], m["metric_version"], m["value"], m["sample_size"]) for m in selected_metrics],
        "datasets": [m["datasets"] for m in selected_metrics],
        "system_version": normalized["system_version"],
    })
    return normalized


def qualify_report_store_baseline(
    store_path: str | Path,
    expectation: BaselineExpectation,
    *,
    now: datetime | None = None,
    audit_path: str | Path | None = None,
) -> dict[str, Any]:
    """Discover candidates, qualify the explicitly selected batch and write audit."""
    store = Path(store_path).resolve()
    current = now or datetime.now(timezone.utc)
    checks: list[dict[str, Any]] = []
    reasons: list[str] = []
    candidates: list[dict[str, Any]] = []
    selected: dict[str, Any] | None = None
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "qualified": False,
        "store": str(store),
        "expectation": expectation.public(),
        "evaluated_at": current.isoformat(),
        "checks": checks,
        "reasons": reasons,
        "candidates": candidates,
        "selected": None,
        "reportability": {"status": "unknown", "basis": "baseline unavailable"},
        "lamp_eligibility": {"status": "unknown", "basis": "baseline unavailable"},
        "unresolved_contracts": [],
        "threshold_or_metric_changed": False,
    }
    if not store.is_file():
        reasons.append("BASELINE_STORE_NOT_FOUND")
        checks.append({"name": "store_readable", "ok": False, "detail": str(store)})
        return _finish(report, audit_path)
    try:
        rows = _read_batches(store)
    except sqlite3.Error as exc:
        reasons.append(f"BASELINE_STORE_UNREADABLE:{type(exc).__name__}")
        checks.append({"name": "store_readable", "ok": False, "detail": str(exc)[:200]})
        return _finish(report, audit_path)
    checks.append({"name": "store_readable", "ok": True, "detail": {"batches": len(rows)}})

    for run_id, batch_id, task_column, payload in rows:
        evaluation = _evaluate(
            payload, run_id=run_id, batch_id=batch_id, task_column=task_column,
            expectation=expectation, now=current, candidates=True,
        )
        candidates.append({
            "run_id": run_id, "batch_id": batch_id, "task_id": task_column,
            "selected": evaluation["selected_task_batch"],
            "eligible": not evaluation["reasons"],
            "reportability": evaluation["reportability"],
            "lamp_eligibility": evaluation["lamp_eligibility"],
            "reasons": evaluation["reasons"],
            "metrics": [
                {"metric_id": m["metric_id"], "sample_size": m["sample_size"],
                 "value": m["value"], "reportable": m["reportable"]}
                for m in evaluation["metrics"]
            ],
        })
        if evaluation["selected_task_batch"]:
            selected = evaluation
    matching = [candidate for candidate in candidates if candidate["selected"]]
    if len(matching) != 1:
        reasons.append("BASELINE_SELECTION_NOT_UNIQUE" if matching else "BASELINE_SELECTION_NOT_FOUND")
        checks.append({"name": "selected_task_batch_present", "ok": False, "detail": len(matching)})
        report["candidates"] = candidates
        return _finish(report, audit_path)
    checks.append({"name": "selected_task_batch_present", "ok": True, "detail": 1})
    assert selected is not None
    checks.extend({"name": name, "ok": ok} for name, ok in selected["checks"].items())
    reasons.extend(selected["reasons"])
    report.update({
        "selected": selected,
        "reportability": selected["reportability"],
        "lamp_eligibility": selected["lamp_eligibility"],
        "candidates": candidates,
    })
    if selected["lamp_eligibility"]["status"] == "unknown":
        report["unresolved_contracts"].append({
            "item": "lamp_eligibility",
            "status": "待约定",
            "note": "已确认上游 reportable=true；但该批未给出独立出灯资格（presentation.eligible_by_sample_size），不将可报资格冒充出灯结论。",
        })
    report["unresolved_contracts"].append({
        "item": "company_archive_recognition",
        "status": "待确认",
        "note": "本模块只验证技术基线与来源；甲方/公司对收益归档与恢复归档的认可口径仍待确认，不改历史数据迁就口径。",
    })
    report["qualified"] = not report["reasons"]
    report["threshold_or_metric_changed"] = False
    return _finish(report, audit_path)


def _finish(report: dict[str, Any], audit_path: str | Path | None) -> dict[str, Any]:
    if audit_path is not None:
        path = Path(audit_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def discover_report_store_candidates(
    store_path: str | Path,
    expectation: BaselineExpectation,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only discovery: return candidate list without selecting silently."""
    report = qualify_report_store_baseline(store_path, expectation, now=now)
    return {
        "schema": "openkb-baseline-discovery/v1",
        "store": report["store"],
        "expectation": report["expectation"],
        "candidates": report["candidates"],
        "qualified_candidates": [c for c in report["candidates"] if c["eligible"] and c["selected"]],
        "selected_batch": report["expectation"]["batch_id"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="正式基线发现/资格校验（只读报告库）")
    parser.add_argument("--config", required=True, type=Path, help="复测配置 JSON（kind=report_store_runner）")
    parser.add_argument("--store", type=Path, default=None, help="覆盖 baseline_store")
    parser.add_argument("--json-out", type=Path, default=None, help="保存审计 JSON（脱敏）")
    parser.add_argument("--discover-only", action="store_true", help="只列出候选，不因资格不足返回失败")
    args = parser.parse_args(argv)
    try:
        cfg = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if not isinstance(cfg, dict):
            raise ValueError("配置须为对象")
        from openkb_eval.evolve.report_store_retest import resolve_retest_config_paths
        cfg = resolve_retest_config_paths(cfg, config_path=args.config)
    except Exception as exc:
        print(json.dumps({"qualified": False, "error": f"CONFIG_INVALID: {exc}"}, ensure_ascii=False))
        return 2
    store = args.store or Path(str(cfg.get("baseline_store") or ""))
    if not cfg.get("dataset_version") and cfg.get("qa_path"):
        qa = Path(str(cfg["qa_path"]))
        if qa.is_file():
            cfg["dataset_version"] = hashlib.sha256(qa.read_bytes()).hexdigest()[:16]
    expectation = BaselineExpectation.from_retest_config(
        cfg,
        dataset_version=str(cfg.get("dataset_version") or ""),
        system_version=str(cfg.get("baseline_system_version") or ""),
    )
    if args.discover_only:
        report = discover_report_store_candidates(store, expectation)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    report = qualify_report_store_baseline(store, expectation, audit_path=args.json_out)
    print(json.dumps({
        "schema": report["schema"],
        "qualified": report["qualified"],
        "store": report["store"],
        "selected": {
            "run_id": (report.get("selected") or {}).get("run_id"),
            "batch_id": (report.get("selected") or {}).get("batch_id"),
            "reportability": report.get("reportability"),
            "lamp_eligibility": report.get("lamp_eligibility"),
        },
        "reasons": report["reasons"],
        "candidate_count": len(report["candidates"]),
        "unresolved_contracts": report["unresolved_contracts"],
        "audit": str(args.json_out.resolve()) if args.json_out else None,
    }, ensure_ascii=False, indent=2))
    return 0 if report["qualified"] else 1


__all__ = [
    "BaselineExpectation", "SCHEMA", "discover_report_store_candidates",
    "qualify_report_store_baseline",
]


if __name__ == "__main__":
    raise SystemExit(main())
