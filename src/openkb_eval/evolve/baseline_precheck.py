"""Pre-implementation baseline precheck and verification-plan lock.

This module is the bridge between baseline qualification and the formal
implementation path.  ``formal_server`` calls
:func:`preimplementation_baseline_lock` before the first target write; the
proposal's ``VERIFICATION / PLAN`` event is the durable lock, while a
``handoff_baseline_precheck`` audit row records the qualification inputs and
outcome.  A precheck failure blocks implementation rather than allowing an
unqualified or drifted baseline to become an applied change.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from openkb_eval.evolve.baseline_qualification import (
    BaselineExpectation,
    qualify_report_store_baseline,
)
from openkb_eval.evolve.qa_baseline_mapping import assess_qa_baseline_mapping

SCHEMA = "openkb-baseline-precheck/v1"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256_json(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _safe_ref(code: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", code)[:120]


def _attach_qa_mapping(report: dict[str, Any], qa_mapping: dict[str, Any]) -> None:
    """Attach the shared QA->baseline mapping result to a precheck report."""
    report["qa_mapping"] = qa_mapping
    checks = report.get("checks")
    if isinstance(checks, list):
        checks.append({
            "name": "qa_mapping",
            "ok": bool(qa_mapping.get("ok")),
            "detail": dict(qa_mapping.get("counts") or {}),
        })
    if not qa_mapping.get("ok"):
        report["reasons"] = list(dict.fromkeys([
            *(report.get("reasons") or []),
            *(qa_mapping.get("reasons") or []),
        ]))
        report["qualified"] = False


def _retest_path(config_path: str | Path) -> Path:
    return Path(config_path).resolve()


def _current_version_from_config(cfg: Mapping[str, Any], config_path: Path) -> str:
    from openkb_eval.evolve.report_store_retest import build_version_reader
    from openkb_eval.evolve.tools.metric_http import _retest_config_base_dir

    base = _retest_config_base_dir(config_path)
    reader = build_version_reader(cfg.get("current_version") or {}, base_dir=base)
    return str(reader())


def _request_version(router: Any, code: str, record: Any) -> str:
    from openkb_eval.agent_core.models import change_component
    from openkb_eval.evolve.proposal_lifecycle import ImplementationRequest

    source = record.submission
    request = ImplementationRequest(
        code, f"baseline-precheck:{code}", "executor", source.target_id,
        change_component(source.proposal.proposal_type), source.is_mock,
    )
    reader = getattr(router, "current_version", None)
    if not callable(reader):
        raise RuntimeError("当前路由器不支持读取真实目标版本")
    return str(reader(request))


def _http_baseline_qualification(
    cfg: Mapping[str, Any], config_path: Path, *, now: datetime,
) -> dict[str, Any]:
    """Read and qualify an HTTP baseline via the same real client used for retest."""
    from openkb_eval.agent_core.models import MetricResultStatus
    from openkb_eval.evolve.tools.metric_http import read_http_baseline_for_qualification

    reason: list[str] = []
    report: dict[str, Any] = {
        "schema": SCHEMA, "qualified": False, "kind": "http",
        "config_path": str(config_path), "evaluated_at": now.isoformat(),
        "reasons": reason, "checks": {}, "selected": None,
        "reportability": {"status": "unknown", "basis": "HTTP baseline not read"},
        "lamp_eligibility": {"status": "unknown", "basis": "HTTP baseline not read"},
        "unresolved_contracts": [{
            "item": "lamp_eligibility", "status": "待约定",
            "note": "HTTP 基线回包只提供可报资格/指标契约；独立出灯资格口径以指标侧确认为准。",
        }],
        "threshold_or_metric_changed": False,
    }
    try:
        baseline_version = str(cfg.get("baseline_version") or "").strip()
        if not baseline_version:
            reason.append("BASELINE_SYSTEM_VERSION_NOT_CONFIGURED")
        # The declared metric transport performs the read; this snapshot is
        # validation-time evidence, never a replacement for the frozen
        # baseline version stored in the config.
        loaded = read_http_baseline_for_qualification(cfg, config_path)
        batch = loaded["batch"]
        current_version = str(loaded["current_version"])
        report["target_version_at_precheck"] = current_version
        if baseline_version and current_version != baseline_version:
            reason.append("TARGET_VERSION_DRIFT_BEFORE_LOCK")
        if batch is None:
            reason.append("BASELINE_NOT_AVAILABLE")
            return report
        report["selected"] = {
            "run_id": batch.task_id, "batch_id": batch.batch_id,
            "measured_at": batch.measured_at.isoformat(),
            "system_version": batch.system_version,
            "scope": batch.scope.model_dump(mode="json"),
            "metrics": [item.model_dump(mode="json") for item in batch.metrics],
            "identity": _sha256_json(batch.model_dump(mode="json", exclude={"retest"})),
            "source": {"record_kind": "formal", "origin": "http_metric_api", "system_version_source": "frozen_config_baseline_version"},
        }
        checks: dict[str, bool] = {}
        checks["scope_match"] = (
            batch.scope.target_id == cfg["target_id"]
            and batch.scope.adapter_id == cfg["adapter_id"]
            and batch.scope.track == cfg["track"]
            and [ref.dataset_id for ref in batch.scope.datasets] == [cfg["dataset_id"]]
        )
        if not checks["scope_match"]:
            reason.append("BASELINE_SCOPE_MISMATCH")
        checks["system_version_match"] = bool(baseline_version) and batch.system_version == baseline_version and current_version == baseline_version
        if not checks["system_version_match"]:
            reason.append("BASELINE_SYSTEM_VERSION_MISMATCH")
        checks["time_before_now"] = batch.measured_at <= now
        if not checks["time_before_now"]:
            reason.append("BASELINE_TIME_INVALID")
        checks["is_mock_false"] = batch.is_mock is False
        if batch.is_mock is not False:
            reason.append("BASELINE_IS_MOCK")
        metrics_ok = True
        for item in batch.metrics:
            if item.metric_id not in metric_ids:
                metrics_ok = False
                reason.append(f"UNEXPECTED_METRIC:{item.metric_id}")
            if item.status is not MetricResultStatus.MEASURABLE or item.value is None or item.sample_size <= 0:
                metrics_ok = False
                reason.append(f"METRIC_NOT_MEASURABLE:{item.metric_id}")
            if not item.metric_version:
                metrics_ok = False
                reason.append(f"METRIC_VERSION_MISSING:{item.metric_id}")
            if item.dataset_id != cfg["dataset_id"]:
                metrics_ok = False
                reason.append(f"DATASET_VERSION_MISMATCH:{item.metric_id}")
            expected = (cfg.get("metric_versions") or {}).get(item.metric_id)
            if expected and item.metric_version != expected:
                metrics_ok = False
                reason.append(f"METRIC_VERSION_MISMATCH:{item.metric_id}")
        checks["metrics_qualified"] = metrics_ok and {item.metric_id for item in batch.metrics} == set(metric_ids)
        if not checks["metrics_qualified"] and not any(item.startswith("METRIC_") for item in reason):
            reason.append("METRICS_NOT_MATCHED")
        report["checks"] = checks
        report["reportability"] = {
            "status": "reportable" if metrics_ok else "not_reportable",
            "basis": "HttpVerificationMetric.read_baseline accepted only real reportable rows (non-offline)",
        }
        report["qualification_evidence"] = "经 HttpVerificationMetric.read_baseline 真实回查；非正式/不可报/诊断行会被映射为 UNCERTAIN 并在此拒绝"
        report["reasons"] = list(dict.fromkeys(reason))
        report["qualified"] = not report["reasons"]
    except Exception as exc:  # noqa: BLE001 - report the concrete blocker
        reason.append(f"HTTP_BASELINE_UNAVAILABLE:{type(exc).__name__}:{str(exc)[:200]}")
        report["reasons"] = list(dict.fromkeys(reason))
    return report


def qualify_configured_baseline(
    config_path: str | Path,
    *,
    audit_path: str | Path | None = None,
    now: datetime | None = None,
    target_version_at_precheck: str | None = None,
) -> dict[str, Any]:
    """Qualify the baseline selected by a retest config without mutating state."""
    path = _retest_path(config_path)
    current = now or _now()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(cfg, dict):
            raise ValueError("顶层不是对象")
        # Expand ${ENV}/%ENV% references and anchor relative paths before any
        # consumer reads baseline_store/qa_path.  The pure helper is shared
        # with build_retest_coordinator() and release/control so capability
        # pages, pre-implementation lock and the runner never disagree.
        from openkb_eval.evolve.report_store_retest import resolve_retest_config_paths
        cfg = resolve_retest_config_paths(cfg, config_path=path)
    except Exception as exc:
        report = {
            "schema": SCHEMA, "qualified": False, "config_path": str(path),
            "evaluated_at": current.isoformat(), "reasons": [f"RETEST_CONFIG_INVALID:{type(exc).__name__}"],
            "checks": {}, "selected": None,
        }
        return _write(report, audit_path)
    kind = str(cfg.get("kind") or "http").strip()
    if kind in {"report_store_runner", "eval_provider_http"}:
        qa_path = Path(str(cfg.get("qa_path") or ""))
        dataset_version = str(cfg.get("dataset_version") or "").strip()
        if not dataset_version and qa_path.is_file():
            dataset_version = hashlib.sha256(qa_path.read_bytes()).hexdigest()[:16]
        version_at_precheck = target_version_at_precheck
        if version_at_precheck is None:
            try:
                version_at_precheck = _current_version_from_config(cfg, path)
            except Exception as exc:  # noqa: BLE001
                version_at_precheck = None
                version_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            else:
                version_error = None
        else:
            version_error = None
        expectation = BaselineExpectation.from_retest_config(
            cfg, dataset_version=dataset_version,
            system_version=str(cfg.get("baseline_system_version") or ""),
        )
        report = qualify_report_store_baseline(
            cfg.get("baseline_store") or "", expectation, now=current,
            audit_path=audit_path,
        )
        # Metadata/fingerprint qualification alone cannot tell that the
        # configured QA rows belong to another identifier space (Wiki-220 vs
        # FastGPT-gold).  Bind the shared mapping guard here; the same helper
        # is used by pre-implementation lock and retest scoring.
        qa_mapping = assess_qa_baseline_mapping(
            qa_path,
            cfg.get("baseline_store") or "",
            dataset_id=str(cfg.get("dataset_id") or ""),
            task_id=str(cfg.get("baseline_task_id") or ""),
            batch_id=str(cfg.get("baseline_batch_id") or ""),
            require_gold=True,
        )
        _attach_qa_mapping(report, qa_mapping)
        # Evaluator-recognised QA-D1 baseline: measurement-only acceptance that
        # leaves the old frozen c639 checks and gain confirmation untouched.
        from openkb_eval.evolve.baseline_acceptance import apply_baseline_acceptance

        report = apply_baseline_acceptance(report, config_path=path, cfg=cfg)
        report["kind"] = kind
        report["config_path"] = str(path)
        report["target_version_at_precheck"] = version_at_precheck
        report["target_version_error"] = version_error
        if version_at_precheck is not None and expectation.system_version and version_at_precheck != expectation.system_version:
            report["reasons"] = list(dict.fromkeys([
                *report["reasons"], "TARGET_VERSION_DRIFT_BEFORE_LOCK",
            ]))
            report["qualified"] = False
        if audit_path is not None:
            _write(report, audit_path)
        return report
    if kind == "http":
        report = _http_baseline_qualification(cfg, path, now=current)
        report["config_path"] = str(path)
        return _write(report, audit_path)
    report = {
        "schema": SCHEMA, "qualified": False, "config_path": str(path),
        "evaluated_at": current.isoformat(), "reasons": [f"RETEST_KIND_UNSUPPORTED:{kind}"],
        "checks": {}, "selected": None,
    }
    return _write(report, audit_path)


def _write(report: dict[str, Any], audit_path: str | Path | None) -> dict[str, Any]:
    if audit_path is not None:
        path = Path(audit_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def preimplementation_baseline_lock(
    service: Any,
    code: str,
    record: Any,
    *,
    config_path: str | Path,
    evidence_dir: str | Path,
) -> dict[str, Any]:
    """Qualify + lock the plan immediately before the first implementation write."""
    from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
    from openkb_eval.evolve.proposal_verification import _plan

    path = _retest_path(config_path)
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(cfg, dict):
            raise ValueError("not an object")
    except Exception as exc:
        raise ProposalLifecycleError("BASELINE_QUALIFICATION_FAILED", f"复测配置不可读：{exc}") from exc
    kind = str(cfg.get("kind") or "http").strip()
    now = _now()
    audit_dir = Path(evidence_dir) / "baseline-prechecks"
    audit_dir.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    audit_file = audit_dir / f"{_safe_ref(code)}-{stamp}.json"
    current_target = None
    try:
        current_target = _request_version(service._formal_router, code, record)
        target_error = None
    except Exception as exc:  # noqa: BLE001
        target_error = f"{type(exc).__name__}: {str(exc)[:200]}"

    if kind == "report_store_runner":
        report = qualify_configured_baseline(
            path, audit_path=audit_file, now=now, target_version_at_precheck=current_target,
        )
        if target_error:
            report["reasons"] = list(dict.fromkeys([*report["reasons"], "TARGET_VERSION_UNREADABLE"]))
            report["target_version_error"] = target_error
            report["qualified"] = False
            _write(report, audit_file)
        if not report.get("qualified"):
            raise ProposalLifecycleError(
                "BASELINE_QUALIFICATION_FAILED",
                "实施前基线校验未通过：" + "; ".join(str(item) for item in (report.get("reasons") or [])[:8]),
            )
        coordinator = getattr(service, "_retest_coordinator", None)
        if coordinator is None:
            raise ProposalLifecycleError("BASELINE_PLAN_UNAVAILABLE", "未配置复测协调器，无法在实施前锁定验证计划")
        try:
            coordinator.ensure_plan(code)
        except Exception as exc:  # noqa: BLE001
            raise ProposalLifecycleError(
                "BASELINE_PLAN_LOCK_FAILED", f"验证计划锁定失败：{type(exc).__name__}: {str(exc)[:300]}",
            ) from exc
    elif kind == "http":
        coordinator = getattr(service, "_retest_coordinator", None)
        if coordinator is None:
            raise ProposalLifecycleError("BASELINE_PLAN_UNAVAILABLE", "未配置复测协调器，无法在实施前锁定验证计划")
        try:
            coordinator.ensure_plan(code)
        except Exception as exc:  # noqa: BLE001
            raise ProposalLifecycleError(
                "BASELINE_QUALIFICATION_FAILED", f"HTTP 基线回查或计划锁定失败：{type(exc).__name__}: {str(exc)[:300]}",
            ) from exc
        report = {
            "schema": SCHEMA, "qualified": True, "kind": "http", "config_path": str(path),
            "evaluated_at": now.isoformat(), "reasons": [],
            "checks": {"plan_locked": True},
            "reportability": {"status": "reportable", "basis": "HTTP baseline reader + frozen plan"},
            "lamp_eligibility": {"status": "unknown", "basis": "出灯资格口径待约定；计划只锁定可复测基线"},
            "unresolved_contracts": [{
                "item": "lamp_eligibility", "status": "待约定",
                "note": "未把可报资格冒充出灯结论。",
            }],
            "threshold_or_metric_changed": False,
            "target_version_at_precheck": current_target,
            "selected": {"run_id": cfg.get("baseline_task_id"), "batch_id": cfg.get("baseline_batch_id")},
        }
    else:
        raise ProposalLifecycleError("BASELINE_QUALIFICATION_FAILED", f"不支持的复测类型：{kind}")

    # Verify the durable plan event against the qualified identity and current target.
    try:
        refreshed = service._formal_store.get(code)
        plan_event, plan = _plan(refreshed)
    except Exception as exc:  # noqa: BLE001
        raise ProposalLifecycleError(
            "BASELINE_PLAN_MISSING", f"实施前未能回读锁定的验证计划：{exc}",
        ) from exc
    selected = report.get("selected") or {}
    plan_baseline = plan.baseline
    if (
        plan_baseline.task_id != str(cfg.get("baseline_task_id") or "")
        or plan_baseline.batch_id != str(cfg.get("baseline_batch_id") or "")
    ):
        raise ProposalLifecycleError(
            "BASELINE_PLAN_MISMATCH", "锁定的验证计划基线与配置的基线不一致",
        )
    if current_target is None:
        raise ProposalLifecycleError(
            "TARGET_VERSION_UNREADABLE", f"实施前无法读取目标版本：{target_error}",
        )
    if plan_baseline.system_version != current_target:
        raise ProposalLifecycleError(
            "TARGET_VERSION_DRIFT_BEFORE_LOCK",
            "实施前目标版本已漂移：锁定的基线版本与当前受控目标不一致",
        )
    if plan_baseline.measured_at > now:
        raise ProposalLifecycleError("BASELINE_TIME_INVALID", "基线测量时间晚于实施前校验时间")
    report["plan_lock"] = {
        "event_ref": plan_event.event_ref,
        "occurred_at": plan_event.occurred_at.isoformat(),
        "baseline_task_id": plan_baseline.task_id,
        "baseline_batch_id": plan_baseline.batch_id,
        "baseline_system_version": plan_baseline.system_version,
        "metric_ids": list(plan.metric_ids),
        "metric_versions": {
            metric_id: plan_baseline.by_metric[metric_id].metric_version
            for metric_id in plan.metric_ids
        },
        "plan_sha256": _sha256_json(plan.model_dump(mode="json")),
        "target_version_at_lock": current_target,
        "selected_batch_identity": selected.get("identity"),
    }
    report["selected_batch_identity"] = selected.get("identity")
    report["qualified"] = True
    report["reasons"] = []
    _write(report, audit_file)
    service._record_baseline_precheck(code, report)
    return report


__all__ = ["SCHEMA", "preimplementation_baseline_lock", "qualify_configured_baseline"]
