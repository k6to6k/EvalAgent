"""Accept the evaluator-recognised QA-D1 historical baseline for measurement.

The evaluator reply (2026-12-23) explicitly recognises ``RUN-20261220-0002`` /
``e5bc16df…`` at QA-D1 / ``ed723a175597a21a`` / corpus ``ec7d57363c7795cb``
(1618 docs / 7203 chunks) as the formal *pre-test baseline*, while the
FastGPT effective deployment version remains unavailable.  The old frozen
``c639…`` snapshot and ``SYSTEM_VERSION_UNVERIFIED`` checks stay untouched for
the old experiments and for gain confirmation.

This module is a narrow, auditable override: it only marks a baseline as
qualified for **measurement / retest observation** when every locked field
matches the signed-off acceptance record exactly.  It never fabricates a real
target version, never unlocks controlled retrieval/config writes and never
allows gain confirmation.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
import json

ACCEPTANCE_SCHEMA = "openkb.baseline-acceptance.v1"
LEGACY_OVERRIDABLE_REASONS = (
    "CORPUS_COMPARABILITY_UNVERIFIED",
    "CORPUS_COMPARABLE",
    "SYSTEM_VERSION_UNVERIFIED",
    "SYSTEM_VERSION_BOUND",
)
MEASUREMENT_SCOPES = ("pretest_measurement", "retest_observation")


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"baseline acceptance must be an object: {path}")
    return data


def acceptance_path(config_path: str | Path, cfg: Mapping[str, Any] | None = None) -> Path | None:
    cfg = cfg or {}
    raw = str(cfg.get("baseline_acceptance_file") or "").strip()
    config = Path(config_path).resolve()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            # Prefer config dir for a bare filename, project root otherwise.
            local = config.parent / candidate
            candidate = local if local.is_file() or len(candidate.parts) == 1 else config.parent.parent / candidate
        return candidate.resolve()
    default = config.parent / "baseline_acceptance.json"
    return default if default.is_file() else None


def load_baseline_acceptance(
    config_path: str | Path, cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    path = acceptance_path(config_path, cfg)
    if path is None:
        return None
    data = _load_json(path)
    if data is None:
        return None
    if data.get("schema") != ACCEPTANCE_SCHEMA:
        raise ValueError(f"baseline acceptance schema must be {ACCEPTANCE_SCHEMA}")
    return {**data, "_path": str(path)}


def _approx(left: Any, right: Any, tol: float = 1e-9) -> bool:
    try:
        return abs(float(left) - float(right)) <= tol
    except (TypeError, ValueError):
        return False


def apply_baseline_acceptance(
    report: dict[str, Any], *, config_path: str | Path, cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply the narrow measurement-only acceptance to a qualification report.

    The function is pure with respect to the input report (mutates and returns
    it) and never changes any threshold, expectation or source file.
    """
    try:
        acceptance = load_baseline_acceptance(config_path, cfg)
    except Exception as exc:  # noqa: BLE001
        report["acceptance"] = {"matched": False, "error": f"{type(exc).__name__}: {exc}"}
        return report
    if acceptance is None:
        return report
    baseline = acceptance.get("baseline") if isinstance(acceptance.get("baseline"), Mapping) else {}
    scopes = [str(x) for x in (acceptance.get("eligible_for") or [])]
    measurement_scope_ok = any(scope in scopes for scope in MEASUREMENT_SCOPES)
    mismatches: list[str] = []
    if not measurement_scope_ok:
        mismatches.append("acceptance record does not authorise measurement scope")
    if not str(acceptance.get("authority") or "").strip():
        mismatches.append("missing acceptance authority")
    selected_metrics_preview = (
        report.get("selected", {}).get("metrics")
        if isinstance(report.get("selected"), Mapping) else None
    ) or []
    derived_dataset_version = next(
        (
            str((m.get("datasets") or [{}])[0].get("version"))
            for m in selected_metrics_preview
            if isinstance(m, Mapping) and isinstance(m.get("datasets"), list) and m.get("datasets")
        ),
        "",
    )
    for field, actual in (
        ("task_id", cfg.get("baseline_task_id")), ("batch_id", cfg.get("baseline_batch_id")),
        ("target_id", cfg.get("target_id")), ("adapter_id", cfg.get("adapter_id")),
        ("track", cfg.get("track")), ("level", cfg.get("level", "T2")),
        ("dataset_id", cfg.get("dataset_id")),
        ("dataset_version", cfg.get("dataset_version") or derived_dataset_version),
    ):
        expected = baseline.get(field)
        if expected is not None and str(actual or "").strip() != str(expected).strip():
            mismatches.append(f"config {field}={actual!r} != accepted {expected!r}")
    accepted_metrics = [str(x) for x in (baseline.get("metric_ids") or [])]
    cfg_metrics = [str(x) for x in (cfg.get("metric_ids") or [])]
    if accepted_metrics and cfg_metrics != accepted_metrics:
        mismatches.append(f"config metric_ids={cfg_metrics!r} != accepted {accepted_metrics!r}")
    selected = report.get("selected") if isinstance(report.get("selected"), Mapping) else {}
    if (
        str(selected.get("run_id") or "") != str(baseline.get("task_id") or "")
        or str(selected.get("batch_id") or "") != str(baseline.get("batch_id") or "")
    ):
        mismatches.append("selected baseline RUN/batch does not match acceptance")
    if str(selected.get("status") or "") != "completed":
        mismatches.append(f"baseline batch status={selected.get('status')!r} is not completed")
    selected_metrics = selected.get("metrics") if isinstance(selected.get("metrics"), list) else []
    if [str(m.get("metric_id")) for m in selected_metrics if isinstance(m, Mapping)] != accepted_metrics:
        mismatches.append("selected baseline metrics do not match accepted metric_ids")
    for metric in selected_metrics:
        if not isinstance(metric, Mapping):
            continue
        if metric.get("reportable") is not True or metric.get("record_kind") != "formal":
            mismatches.append("selected baseline metric is not formal/reportable")
        if metric.get("sample_size") != baseline.get("sample_size"):
            mismatches.append(f"sample_size={metric.get('sample_size')!r} != accepted {baseline.get('sample_size')!r}")
        if not _approx(metric.get("value"), baseline.get("value")):
            mismatches.append(f"value={metric.get('value')!r} != accepted {baseline.get('value')!r}")
        datasets = metric.get("datasets") if isinstance(metric.get("datasets"), list) else []
        if not datasets or any(
            str(ds.get("dataset_id")) != str(baseline.get("dataset_id"))
            or str(ds.get("version")) != str(baseline.get("dataset_version"))
            for ds in datasets if isinstance(ds, Mapping)
        ):
            mismatches.append("selected baseline dataset does not match acceptance")
    legacy_reasons = [str(x) for x in (report.get("reasons") or [])]
    other_reasons = [r for r in legacy_reasons if r not in LEGACY_OVERRIDABLE_REASONS]
    # QA mapping failure, trigger/scope mismatch, non-reportable etc. are never
    # overridden by a measurement acceptance record.
    if other_reasons:
        mismatches.append("other qualification failures: " + ", ".join(other_reasons[:6]))
    matched = not mismatches
    report.setdefault("legacy_qualification", {})
    report["legacy_qualification"] = {
        "qualified": bool(report.get("qualified")),
        "reasons": legacy_reasons,
        "checks": report.get("checks") if isinstance(report.get("checks"), (list, dict)) else {},
        "system_version": report.get("system_version"),
        "corpus_binding": (report.get("source") or {}).get("corpus_binding")
        if isinstance(report.get("source"), Mapping) else None,
    }
    report["acceptance"] = {
        "matched": matched,
        "schema": acceptance.get("schema"),
        "authority": acceptance.get("authority"),
        "accepted_at": acceptance.get("accepted_at"),
        "acceptance_file": acceptance.get("_path"),
        "eligible_for": scopes,
        "measurement_scope_ok": measurement_scope_ok,
        "gain_confirmation_eligible": False,
        "mismatches": mismatches,
        "corpus_version": baseline.get("corpus_version"),
        "corpus_docs": baseline.get("docs"),
        "corpus_chunks": baseline.get("chunks"),
        "k": baseline.get("k"),
        "note": acceptance.get("note"),
    }
    if matched:
        report["qualified"] = True
        report["reasons"] = []
        report["qualified_for"] = list(MEASUREMENT_SCOPES)
        report["measurement_only"] = True
        report["gain_confirmation_eligible"] = False
        report["acceptance_override"] = True
        # Replace only the two legacy gates, retaining the original values in
        # legacy_qualification and in the version block below.
        report.setdefault("system_version", {})
        report["system_version"] = {
            "expected": cfg.get("baseline_system_version"),
            "bound": False,
            "source": "acceptance_record_unverified_observation",
            "note": "指标侧已认可该历史前测；FastGPT 生效版本仍不可得，仅用于测量/复测观察，不用于收益确认",
        }
        report["corpus_acceptance"] = {
            "version_hash": baseline.get("corpus_version"),
            "docs": baseline.get("docs"), "chunks": baseline.get("chunks"),
            "source": "evaluator_reply_acceptance; live audit baseline ec7d verified at 2026-12-23",
            "old_frozen_snapshot": "c6390efdbf7851de (1613/7198) retained for old experiments/trend only",
        }
        overrides = {
            "accepted_baseline_match": True,
            "accepted_corpus": True,
            "measurement_scope_only": True,
            "system_version_bound": False,
            "gain_confirmation_allowed": False,
        }
        current_checks = report.get("checks")
        if isinstance(current_checks, list):
            current_checks.extend({"name": k, "ok": v, "detail": "acceptance_override"} for k, v in overrides.items())
        else:
            report["checks"] = {**(current_checks if isinstance(current_checks, dict) else {}), **overrides}
        report["unresolved_contracts"] = [
            {
                "item": "fastgpt_effective_version",
                "status": "不可得（外部）",
                "note": "不把语料 versionHash 或 Wiki 配置摘要当 FastGPT 生效版本；收益确认仍需版本与受控变更凭证。",
            }
        ]
    else:
        report["qualified"] = False
        report["reasons"] = list(dict.fromkeys([
            *legacy_reasons,
            *(["ACCEPTED_BASELINE_MISMATCH"] if measurement_scope_ok else []),
        ]))
        report["accepted_baseline_mismatches"] = mismatches
    return report


__all__ = [
    "ACCEPTANCE_SCHEMA", "acceptance_path", "apply_baseline_acceptance",
    "load_baseline_acceptance",
]
