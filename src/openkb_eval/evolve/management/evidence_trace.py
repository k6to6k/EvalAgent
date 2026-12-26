"""Same-order evidence trace and evolution-archive query filters (P0-9 / 11-P02).

The helpers in this module are read-only projections over the *same-db*
``FormalProposalStore`` lifecycle plus the management event/RUN/archive rows.
They never write, never start a measurement and never call a provider.

Identifier semantics (see also ``IDENTIFIER_SEMANTICS``):

* ``baseline_task_id`` -- the task id locked in the verification PLAN.  With the
  ``report_store_runner`` provider it is the baseline report store's local
  ``run_id`` (for example ``RUN-20261221-0001``), not a management RUN pk.
* ``run_id`` in a ``report-store://<batch>/<metric>?run=&task=`` result ref --
  the *source report store's local* run id.  Independent report stores (one per
  retest request) may legally reuse the same display string.
* ``task_id`` in the observation batch -- the retest task id (``RETEST-...``),
  matching the request's durable TASK event.
* ``scope.task_id`` (shared-input caliber / batch payload) -- the anchor task
  of the shared target, never the retest task and never a management RUN link.
* management RUN -- ``run.id`` in the management DB.  The only authoritative
  batch -> RUN links are ``management_run_meta.request_id ==
  "sync-report-store:<batch>"`` (with ``run_code == batch_id``) and a
  report-store projection (``run_code == batch_id`` + caliber schema).  A
  report-store local ``RUN-...`` string alone is *not* a management RUN link.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from openkb_eval.evolve.management.common import ApiError, parse_pagination, sqlite_json

LOCAL_REPORT_RUN_RE = re.compile(r"^RUN-\d{8}-\d{4}$")
PENDING_OBSERVATION_ISSUES = frozenset({
    "RESULT_PENDING", "SUBMISSION_UNKNOWN", "RESULT_QUERY_UNKNOWN",
})
ROLLBACK_CYCLE_PREFIX = "rollback:"

IDENTIFIER_SEMANTICS = {
    "baseline_task_id": (
        "验证方案锁定的前测任务号；report_store_runner 下等于前测报告库本地 run_id"
        "（如 RUN-20261221-0001），不是管理 RUN 主键。"
    ),
    "result_ref.run": (
        "来源报告库本地 run_id。独立报告库（每个复测请求一个 out_dir）可合法同名，"
        "不能单独映射管理 RUN。"
    ),
    "result_ref.task": (
        "复测任务号（RETEST-...）或前测任务号，必须与批次 task_id、TASK 事件及请求 task 一致。"
    ),
    "scope.task_id": (
        "共享输入 caliber_json.task_id（或批次 payload scope.task_id），是被测目标的锚点标识；"
        "不是复测任务号，也不能代替管理 RUN 关联。"
    ),
    "management_run": (
        "同库 run.id。仅由权威 batch→RUN 关联（sync-report-store:<batch> + run_code==batch_id，"
        "或 run_code==batch_id 的 report-store 投影）解析；历史同名管理 RUN 不得误命中。"
    ),
    "verification_run_id": (
        "关单时写入 event.verification_run_id 的最终锁定观察周期管理 RUN；恢复复测"
        "（rollback_recovery_archive）永不覆盖它，也不得冒充收益确认。"
    ),
}


# ---------------------------------------------------------------------------
# small utilities
# ---------------------------------------------------------------------------


def is_report_store_local_run(run_code: Any) -> bool:
    """True for the report store's local ``RUN-YYYYMMDD-NNNN`` namespace."""
    return isinstance(run_code, str) and bool(LOCAL_REPORT_RUN_RE.fullmatch(run_code.strip()))


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _events(record: Any, event_type: str | None = None, *, phase: str | None = None,
            cycle_id: str | None = None) -> list[Any]:
    found = []
    for event in getattr(record, "later_events", ()) or ():
        detail = event.detail or {}
        if event_type is not None and event.event_type != event_type:
            continue
        if phase is not None and detail.get("phase") != phase:
            continue
        if cycle_id is not None and detail.get("cycle_id") != cycle_id:
            continue
        found.append(event)
    return found


def parse_result_ref(ref: Any) -> dict[str, Any] | None:
    """Parse a report-store or HTTP metric result reference without guessing."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    try:
        parsed = urlsplit(ref.strip())
    except ValueError:
        return None
    query = parse_qs(parsed.query, keep_blank_values=True)
    scheme = parsed.scheme.lower()
    path = unquote(parsed.path.lstrip("/")) or None
    netloc = unquote(parsed.netloc) or None
    out: dict[str, Any] = {
        "locator": ref.strip(), "scheme": scheme or None, "netloc": netloc, "path": path,
        "run_ids": [str(value).strip() for value in query.get("run", []) if str(value).strip()],
        "task_ids": [str(value).strip() for value in query.get("task", []) if str(value).strip()],
        "evidence": next((str(value) for value in query.get("evidence", []) if str(value)), None),
    }
    if scheme == "report-store":
        out.update({"source_kind": "report_store", "batch_id": netloc, "metric": path})
    elif scheme in {"http", "https"} or (path or "").startswith("metrics/"):
        out.update({"source_kind": "http_metric_api", "batch_id": None, "metric": path})
    else:
        out.update({"source_kind": scheme or "unknown", "batch_id": None, "metric": path})
    return out


def _first_result_ref(batch: Mapping[str, Any] | None) -> str | None:
    if not isinstance(batch, Mapping):
        return None
    for metric in batch.get("metrics") or []:
        if isinstance(metric, Mapping):
            ref = metric.get("result_ref")
            if isinstance(ref, str) and ref.strip():
                return ref
    return None


def source_report_store_for(
    service: Any, *, request_id: str | None, batch: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Locate the source report store of an observation without using it for RUN binding.

    The report-store locator is persisted in the observation itself.  When the
    host has a real retest provider wired, its per-request ledger maps the
    durable request id to the request's ``out_dir``; that path is exposed as
    ``store_path``.  The ledger is read-only and its absence only means the
    absolute path is unavailable - locator/batch/run/task still identify the
    record.
    """
    ref = _first_result_ref(batch)
    parsed = parse_result_ref(ref)
    result: dict[str, Any] = {
        "source_kind": parsed.get("source_kind") if parsed else None,
        "locator": ref,
        "scheme": parsed.get("scheme") if parsed else None,
        "run_ids": list(parsed.get("run_ids") or []) if parsed else [],
        "source_run_id": (parsed.get("run_ids") or [None])[0] if parsed else None,
        "task_ids": list(parsed.get("task_ids") or []) if parsed else [],
        "batch_id": (parsed.get("batch_id") if parsed else None)
        or (batch.get("batch_id") if isinstance(batch, Mapping) else None),
        "evidence_fingerprint": parsed.get("evidence") if parsed else None,
        "store_path": None,
        "store_dir": None,
        "resolved_from": "result_ref" if ref else "missing_result_ref",
        "ledger_status": None,
        "ledger_batch_id": None,
        "ledger_run_id": None,
        "ledger_task_id": None,
        "note": None,
    }
    if not ref or result["source_kind"] != "report_store" or not request_id:
        return result
    coordinator = getattr(service, "_retest_coordinator", None)
    provider = getattr(coordinator, "provider", None) if coordinator is not None else None
    ledger_path = getattr(provider, "ledger_path", None) if provider is not None else None
    if ledger_path is None and provider is not None:
        retests_dir = getattr(provider, "retests_dir", None)
        if retests_dir:
            ledger_path = Path(retests_dir) / "retest_ledger.sqlite3"
    if ledger_path is not None and Path(ledger_path).is_file():
        conn = None
        try:
            conn = sqlite3.connect(
                f"{Path(ledger_path).resolve().as_uri()}?mode=ro", uri=True, timeout=2,
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT request_id, status, out_dir, run_id, batch_id, task_id "
                "FROM retest_requests WHERE request_id = ?", (str(request_id),),
            ).fetchone()
            if row is not None:
                result["ledger_status"] = row["status"]
                result["ledger_batch_id"] = row["batch_id"]
                result["ledger_run_id"] = row["run_id"]
                result["ledger_task_id"] = row["task_id"]
                ledger_batch = row["batch_id"]
                expected_batch = result["batch_id"]
                if ledger_batch and expected_batch and ledger_batch != expected_batch:
                    result["note"] = (
                        "retest ledger 的 batch 与观察批次不一致，未采用其路径；"
                        "以观察批次 locator 为准"
                    )
                elif row["out_dir"]:
                    out_dir = Path(row["out_dir"])
                    result["store_dir"] = str(out_dir)
                    result["store_path"] = str(out_dir / "report_store.db")
                    result["resolved_from"] = "retest_ledger"
        except (sqlite3.Error, OSError, ValueError):
            result["note"] = "retest ledger 不可读，保留 result_ref 定位"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    else:
        result["note"] = (
            "未装配可读的 retest ledger；来源报告库按 locator 的 scheme/batch/run/task 定位"
        )
    return result


def _run_view(service: Any, run_id: Any, *, binding: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    try:
        row = service._connection.execute(
            "SELECT r.id, r.run_code, r.adapter_id, r.status, r.created_at, r.finished_at, "
            "r.operator, m.deleted_at FROM run r "
            "LEFT JOIN management_run_meta m ON m.run_id = r.id WHERE r.id = ?",
            (int(run_id),),
        ).fetchone()
    except (TypeError, ValueError, sqlite3.Error):
        return None
    if row is None:
        return None
    out: dict[str, Any] = {
        "run_id": int(row["id"]), "run_code": row["run_code"], "status": row["status"],
        "adapter_id": row["adapter_id"], "created_at": row["created_at"],
        "finished_at": row["finished_at"], "deleted_at": row["deleted_at"],
    }
    if binding is not None:
        out.update({
            "source": binding.get("source"), "cycle_id": binding.get("cycle_id"),
            "batch_id": binding.get("batch_id"), "task_id": binding.get("task_id"),
            "locator_run": binding.get("locator_run"),
            "collision_ignored": bool(binding.get("collision_ignored")),
        })
    return out


def _event_row_for_proposal(service: Any, proposal_ref: str) -> Any:
    conn = service._connection
    try:
        row = conn.execute(
            "SELECT c.id AS change_request_id, COALESCE(c.loop_id, d.loop_id) AS loop_id "
            "FROM change_request c LEFT JOIN handoff_proposal_queue q ON q.proposal_id = c.id "
            "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
            "WHERE c.chg_code = ?", (proposal_ref,),
        ).fetchone()
        if row is None or row["loop_id"] is None:
            return None
        return conn.execute(
            "SELECT e.* FROM evolution_loop l JOIN event e ON e.id = l.event_id WHERE l.id = ?",
            (int(row["loop_id"]),),
        ).fetchone()
    except sqlite3.Error:
        return None


def _plan_and_cycles(record: Any) -> tuple[Any | None, list[Any]]:
    from openkb_eval.evolve.proposal_verification import _cycles, _plan

    try:
        _, plan = _plan(record)
    except Exception:  # noqa: BLE001 - a missing plan is reported as a trace gap
        plan = None
    try:
        cycles = list(_cycles(record)) if plan is not None else []
    except Exception:  # noqa: BLE001
        cycles = []
    return plan, cycles


def resolve_expected_verification_run(service: Any, row: Any, record: Any) -> dict[str, Any]:
    """Resolve the management RUN of the final locked gain observation cycle.

    This mirrors the closeout binding: it uses the same authoritative
    batch -> RUN resolution as ``ack_event``.  A failure is returned as an
    explicit error object instead of being guessed from a local RUN string.
    """
    plan, cycles = _plan_and_cycles(record)
    if plan is None:
        return {"cycle_id": None, "run_id": None, "error": "VERIFICATION_PLAN_MISSING"}
    if not cycles:
        return {"cycle_id": None, "run_id": None, "error": "VERIFICATION_CYCLES_NOT_LOCKED"}
    cycle = cycles[-1]
    observations = _events(record, "VERIFICATION", phase="OBSERVATION", cycle_id=cycle.cycle_id)
    comparable = [
        event for event in observations
        if isinstance((event.detail or {}).get("batch"), dict) and not (event.detail or {}).get("issues")
    ]
    chosen = comparable[-1] if comparable else (observations[-1] if observations else None)
    batch = (chosen.detail or {}).get("batch") if chosen is not None else None
    out: dict[str, Any] = {
        "cycle_id": cycle.cycle_id, "batch_id": None, "task_id": None,
        "observation_ref": getattr(chosen, "event_ref", None), "run_id": None,
        "run_code": None, "source": None, "locator_run": None, "run": None,
    }
    if chosen is None or not isinstance(batch, dict) or not batch:
        out["error"] = "VERIFICATION_OBSERVATION_MISSING"
        return out
    out["batch_id"] = batch.get("batch_id")
    out["task_id"] = batch.get("task_id")
    if row is None:
        out["error"] = "EVENT_NOT_FOUND"
        return out
    try:
        binding = service._bind_observation_batch(row, batch, cycle_id=cycle.cycle_id)
    except ApiError as exc:
        out["error"] = exc.message
        return out
    except Exception as exc:  # noqa: BLE001 - trace must remain readable
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out.update({
        "run_id": int(binding["run_id"]), "run_code": binding.get("run_code"),
        "source": binding.get("source"), "locator_run": binding.get("locator_run"),
        "run": _run_view(service, binding["run_id"], binding=binding),
    })
    return out


# ---------------------------------------------------------------------------
# proposal evidence trace
# ---------------------------------------------------------------------------


def _metric_view(metric: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "metric_id": metric.get("metric_id"), "metric_version": metric.get("metric_version"),
        "unit": metric.get("unit"), "status": metric.get("status"), "value": metric.get("value"),
        "sample_size": metric.get("sample_size"), "dataset_id": metric.get("dataset_id"),
        "ci_lower": metric.get("ci_lower"), "ci_upper": metric.get("ci_upper"),
        "reason": metric.get("reason"), "result_ref": metric.get("result_ref"),
    }


def _batch_view(batch: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(batch, Mapping):
        return None
    scope = batch.get("scope") if isinstance(batch.get("scope"), Mapping) else {}
    return {
        "task_id": batch.get("task_id"), "batch_id": batch.get("batch_id"),
        "measured_at": batch.get("measured_at"), "system_version": batch.get("system_version"),
        "is_mock": batch.get("is_mock"),
        "scope": {
            "target_id": scope.get("target_id"), "adapter_id": scope.get("adapter_id"),
            "track": scope.get("track"), "sampling_ref": scope.get("sampling_ref"),
            "datasets": list(scope.get("datasets") or []) if isinstance(scope.get("datasets"), list) else [],
        },
        "retest": batch.get("retest"),
        "metrics": [
            _metric_view(item) for item in (batch.get("metrics") or []) if isinstance(item, Mapping)
        ],
    }


def _batch_metric_ids(batch: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(batch, Mapping):
        return []
    found: list[str] = []
    for item in batch.get("metrics") or []:
        if isinstance(item, Mapping) and item.get("metric_id"):
            code = str(item["metric_id"])
            if code not in found:
                found.append(code)
    return found


def _recovery_state(service: Any, record: Any, archive: Mapping[str, Any] | None) -> dict[str, Any]:
    progress_reader = getattr(service, "_retest_progress", None)
    if callable(progress_reader):
        try:
            progress = progress_reader(record, archive)
            if isinstance(progress, dict):
                return progress
        except Exception:  # noqa: BLE001 - readback must remain available
            pass
    if archive is not None:
        return {
            "state": "ARCHIVED", "retryable": False, "task_id": archive.get("task_id"),
            "cycle_id": archive.get("cycle_id"), "archive": dict(archive), "issues": [],
            "note": "恢复归档不可等同于收益确认",
        }
    return {"state": "NOT_REQUIRED", "retryable": False, "issues": [], "note": "尚未成功撤销"}


def build_proposal_evidence_trace(service: Any, proposal_ref: str) -> dict[str, Any] | None:
    """Build the read-only same-order evidence chain for one formal proposal.

    Returns ``None`` when the identifier is not a same-db formal proposal.
    Every unresolved link is reported under ``gaps`` instead of being guessed.
    """
    store = service._same_db_formal_reader()
    if store is None:
        return None
    try:
        record = store.get(proposal_ref)
    except Exception:  # noqa: BLE001 - unknown/legacy identifiers keep old readback
        return None
    if record is None:
        return None

    conn = service._connection
    event_row = _event_row_for_proposal(service, proposal_ref)
    event_id = int(event_row["id"]) if event_row is not None else None
    event_code = str(event_row["event_code"]) if event_row is not None else None
    plan, cycles = _plan_and_cycles(record)
    gaps: list[str] = []

    submission = record.submission
    proposal = submission.proposal
    change_row = None
    try:
        change_row = conn.execute(
            "SELECT c.id, c.chg_code, c.loop_id, c.target_name, c.status AS db_status, "
            "c.rollback_status AS db_rollback_status, c.title, c.required_approvals, "
            "c.current_approvals, c.risk_level "
            "FROM change_request c LEFT JOIN handoff_proposal_queue q ON q.proposal_id = c.id "
            "LEFT JOIN handoff_proposal_draft d ON d.proposal_ref = q.proposal_ref "
            "WHERE c.chg_code = ?", (proposal_ref,),
        ).fetchone()
    except sqlite3.Error:
        change_row = None
    loop_pk = None
    if change_row is not None and change_row["loop_id"] is not None:
        loop_pk = int(change_row["loop_id"])
    loop_code = None
    if event_id is not None:
        try:
            loop_row = conn.execute(
                "SELECT id, loop_code FROM evolution_loop WHERE event_id = ? ORDER BY id DESC LIMIT 1",
                (event_id,),
            ).fetchone()
            if loop_row is not None:
                loop_pk = loop_pk if loop_pk is not None else int(loop_row["id"])
                loop_code = loop_row["loop_code"]
        except sqlite3.Error:
            pass

    # -- approvals ---------------------------------------------------------
    approvals: list[dict[str, Any]] = []
    for event in record.later_events:
        if event.event_type != "APPROVAL":
            continue
        detail = event.detail or {}
        approvals.append({
            "event_ref": event.event_ref, "actor": event.actor,
            "role": detail.get("role"), "decision": detail.get("decision"),
            "reason": detail.get("reason"), "occurred_at": _iso(event.occurred_at),
        })

    # -- implementation receipts ------------------------------------------
    implementation: list[dict[str, Any]] = []
    applied_receipt: dict[str, Any] | None = None
    for event in record.later_events:
        if event.event_type != "IMPLEMENTATION":
            continue
        detail = event.detail or {}
        receipt = detail.get("receipt") if isinstance(detail.get("receipt"), dict) else None
        entry = {
            "event_ref": event.event_ref, "actor": event.actor,
            "occurred_at": _iso(event.occurred_at),
            "request_id": detail.get("request_id"),
            "status": (receipt or {}).get("status") or detail.get("status"),
            "receipt_ref": (receipt or {}).get("receipt_ref"),
            "before_version": (receipt or {}).get("before_version"),
            "after_version": (receipt or {}).get("after_version"),
            "effective_at": (receipt or {}).get("effective_at"),
            "receipt": receipt,
        }
        implementation.append(entry)
        if entry["status"] == "APPLIED" and receipt is not None:
            applied_receipt = entry

    # -- baseline / locked plan -------------------------------------------
    baseline = None
    gain_policy = None
    metric_ids: list[str] = []
    if plan is not None:
        baseline = _batch_view(plan.baseline.model_dump(mode="json"))
        metric_ids = list(plan.metric_ids)
        if plan.gain_policy is not None:
            gain_policy = plan.gain_policy.model_dump(mode="json")
    else:
        gaps.append("缺少锁定的验证方案（VERIFICATION PLAN）")

    # -- two locked gain observation cycles --------------------------------
    observations: list[dict[str, Any]] = []
    for index, cycle in enumerate(cycles):
        requests = _events(record, "VERIFICATION", phase="REQUEST", cycle_id=cycle.cycle_id)
        tasks = _events(record, "VERIFICATION", phase="TASK", cycle_id=cycle.cycle_id)
        observed = _events(record, "VERIFICATION", phase="OBSERVATION", cycle_id=cycle.cycle_id)
        last = observed[-1] if observed else None
        detail = (last.detail or {}) if last is not None else {}
        batch = detail.get("batch") if isinstance(detail.get("batch"), dict) else None
        issues = [str(item) for item in (detail.get("issues") or [])] if last is not None else []
        request_event = requests[0] if requests else None
        request_id = (request_event.detail or {}).get("request_id") if request_event is not None else None
        task_event = tasks[0] if tasks else None
        batch_task = batch.get("task_id") if batch else None
        entry: dict[str, Any] = {
            "cycle_id": cycle.cycle_id, "order": index + 1,
            "measurement_purpose": "post_apply_gain_observation",
            "starts_at": _iso(cycle.starts_at), "ends_at": _iso(cycle.ends_at),
            "request_id": request_id,
            "task_id": (task_event.detail or {}).get("task_id") if task_event is not None else batch_task,
            "batch_id": batch.get("batch_id") if batch else None,
            "observation_recorded": bool(observed),
            "comparable": bool(batch is not None and not issues),
            "issues": issues,
            "measured_at": batch.get("measured_at") if batch else None,
            "system_version": batch.get("system_version") if batch else None,
            "batch": _batch_view(batch),
            "source_report_store": source_report_store_for(
                service, request_id=request_id, batch=batch,
            ) if batch else None,
            "verification_run": None,
            "verification_run_error": None,
            "event_refs": {
                "request": getattr(request_event, "event_ref", None),
                "task": getattr(task_event, "event_ref", None),
                "observation": getattr(last, "event_ref", None),
            },
        }
        if batch and event_row is not None:
            try:
                binding = service._bind_observation_batch(
                    event_row, batch, cycle_id=cycle.cycle_id,
                )
            except ApiError as exc:
                entry["verification_run_error"] = exc.message
                gaps.append(f"观察周期 {cycle.cycle_id} 未解析到唯一管理 RUN：{exc.message}")
            except Exception as exc:  # noqa: BLE001
                entry["verification_run_error"] = f"{type(exc).__name__}: {exc}"
                gaps.append(f"观察周期 {cycle.cycle_id} 解析管理 RUN 失败：{exc}")
            else:
                entry["verification_run"] = _run_view(service, binding["run_id"], binding=binding)
        elif batch and event_row is None:
            entry["verification_run_error"] = "事件未在管理库中定位"
            gaps.append(f"观察周期 {cycle.cycle_id} 无法解析管理 RUN：事件未在管理库中定位")
        else:
            entry["verification_run_error"] = "尚无观察批次"
        observations.append(entry)

    # -- verdict / gain archive -------------------------------------------
    archive_obj = None
    try:
        archive_obj = store.get_archive(proposal_ref)
    except Exception:  # noqa: BLE001
        archive_obj = None
    archive_row = None
    try:
        archive_row = conn.execute(
            "SELECT a.*, c.chg_code AS proposal_ref FROM evolution_archive a "
            "JOIN change_request c ON c.id = a.proposal_id WHERE c.chg_code = ?",
            (proposal_ref,),
        ).fetchone()
    except sqlite3.Error:
        archive_row = None
    verdict_detail = ((archive_obj.verdict.detail or {}) if archive_obj is not None else {})
    archive_type = None
    if archive_row is not None:
        archive_type = str(archive_row["verdict"])
    elif archive_obj is not None:
        archive_type = "falsified" if archive_obj.verdict.resulting_status == "EXPIRED" else "gain_confirmed"
    verdict: dict[str, Any] | None = None
    if archive_obj is not None or archive_row is not None or any(
        _events(record, "VERIFICATION", phase="VERDICT") for _ in [0]
    ):
        verdict_events = _events(record, "VERIFICATION", phase="VERDICT")
        verdict_event = verdict_events[0] if verdict_events else None
        detail = (verdict_event.detail or {}) if verdict_event is not None else verdict_detail
        verdict = {
            "archive_type": archive_type,
            "verdict_code": archive_type,
            "resulting_status": getattr(archive_obj.verdict, "resulting_status", None)
            if archive_obj is not None else getattr(verdict_event, "resulting_status", None),
            "archive_ref": getattr(archive_obj, "archive_ref", None),
            "reason": detail.get("reason"),
            "decision_kind": detail.get("decision_kind"),
            "comparisons": detail.get("comparisons"),
            "observation_refs": detail.get("observation_refs"),
            "rollback_required": detail.get("rollback_required"),
            "verdict_event_ref": getattr(verdict_event, "event_ref", None),
            "closed_at": archive_row["closed_at"] if archive_row is not None else None,
            "rollback_at": archive_row["rollback_at"] if archive_row is not None else None,
            "improvement_path": archive_row["improvement_path"] if archive_row is not None else None,
            "gain_value": archive_row["gain_value"] if archive_row is not None else None,
            "gain_unit": archive_row["gain_unit"] if archive_row is not None else None,
            "archived": archive_obj is not None and archive_row is not None,
        }
    if record.status.value in {"CONFIRMED", "EXPIRED"} and not (verdict and verdict["archived"]):
        gaps.append("提案已有最终判定但缺少同库 evolution_archive 正式档案")

    # -- rollback receipts & recovery retest -------------------------------
    rollback_events = _events(record, "ROLLBACK")
    receipts: list[dict[str, Any]] = []
    for event in rollback_events:
        detail = event.detail or {}
        receipt = detail.get("receipt") if isinstance(detail.get("receipt"), dict) else None
        if receipt is None:
            continue
        receipts.append({
            "event_ref": event.event_ref, "actor": event.actor,
            "occurred_at": _iso(event.occurred_at),
            "request_id": detail.get("request_id"),
            "reason": detail.get("reason") or receipt.get("reason"),
            "status": receipt.get("status"),
            "receipt_ref": receipt.get("receipt_ref"),
            "before_version": receipt.get("before_version"),
            "after_version": receipt.get("after_version"),
            "executed_at": receipt.get("executed_at"),
            "authorization_ref": receipt.get("authorization_ref"),
            "implementation_event_ref": receipt.get("implementation_event_ref"),
            "receipt": receipt,
        })
    rollback_receipt = next(
        (item for item in reversed(receipts) if item["status"] == "SUCCEEDED"), None,
    )
    recovery_archive = None
    reader = getattr(store, "get_rollback_recovery", None)
    if callable(reader):
        try:
            recovery_archive = reader(proposal_ref)
        except Exception:  # noqa: BLE001
            recovery_archive = None
    recovery_retest: dict[str, Any] | None = None
    recovery_cycle_id = None
    if isinstance(recovery_archive, Mapping):
        recovery_cycle_id = recovery_archive.get("cycle_id")
    elif rollback_receipt is not None:
        recovery_cycle_id = f"{ROLLBACK_CYCLE_PREFIX}{rollback_receipt['event_ref']}"
    if recovery_cycle_id:
        recovery_requests = _events(
            record, "VERIFICATION", phase="REQUEST", cycle_id=str(recovery_cycle_id),
        )
        recovery_tasks = _events(
            record, "VERIFICATION", phase="TASK", cycle_id=str(recovery_cycle_id),
        )
        recovery_observations = _events(
            record, "VERIFICATION", phase="OBSERVATION", cycle_id=str(recovery_cycle_id),
        )
        r_request = recovery_requests[0] if recovery_requests else None
        r_task = recovery_tasks[0] if recovery_tasks else None
        r_last = recovery_observations[-1] if recovery_observations else None
        r_detail = (r_last.detail or {}) if r_last is not None else {}
        r_batch = r_detail.get("batch") if isinstance(r_detail.get("batch"), dict) else None
        if recovery_archive is not None and isinstance(recovery_archive.get("batch"), Mapping):
            r_batch = dict(recovery_archive["batch"])
        r_request_id = (
            (r_request.detail or {}).get("request_id") if r_request is not None else None
        ) or ((r_batch or {}).get("retest") or {}).get("request_id")
        r_entry: dict[str, Any] = {
            "measurement_purpose": "rollback_recovery_retest",
            "cycle_id": str(recovery_cycle_id),
            "rollback_ref": (
                recovery_archive.get("rollback_ref") if isinstance(recovery_archive, Mapping)
                else (rollback_receipt or {}).get("event_ref")
            ),
            "request_id": r_request_id,
            "task_id": (
                recovery_archive.get("task_id") if isinstance(recovery_archive, Mapping) else None
            ) or ((r_task.detail or {}).get("task_id") if r_task is not None else None)
            or ((r_batch or {}).get("task_id")),
            "batch_id": (r_batch or {}).get("batch_id"),
            "issues": [str(item) for item in (r_detail.get("issues") or [])],
            "batch": _batch_view(r_batch),
            "source_report_store": source_report_store_for(
                service, request_id=r_request_id, batch=r_batch,
            ) if r_batch else None,
            "archive": dict(recovery_archive) if isinstance(recovery_archive, Mapping) else None,
            "archive_type": "rollback_recovery_archive" if recovery_archive is not None else None,
            "archive_ref": recovery_archive.get("archive_ref") if isinstance(recovery_archive, Mapping) else None,
            "verdict": recovery_archive.get("verdict") if isinstance(recovery_archive, Mapping) else None,
            "archived_at": recovery_archive.get("archived_at") if isinstance(recovery_archive, Mapping) else None,
            "is_gain_confirmation": False,
            "kind": "rollback_recovery_not_gain",
            "verification_run": None,
            "verification_run_error": None,
            "event_refs": {
                "request": getattr(r_request, "event_ref", None),
                "task": getattr(r_task, "event_ref", None),
                "observation": getattr(r_last, "event_ref", None),
            },
        }
        if r_batch and event_row is not None:
            try:
                r_binding = service._bind_observation_batch(
                    event_row, r_batch, cycle_id=str(recovery_cycle_id),
                )
            except ApiError as exc:
                r_entry["verification_run_error"] = exc.message
            except Exception as exc:  # noqa: BLE001
                r_entry["verification_run_error"] = f"{type(exc).__name__}: {exc}"
            else:
                r_entry["verification_run"] = _run_view(
                    service, r_binding["run_id"], binding=r_binding,
                )
        recovery_retest = r_entry
    recovery_progress = _recovery_state(service, record, recovery_archive)
    if (
        rollback_receipt is not None
        and recovery_archive is None
        and recovery_progress.get("state") in {"BLOCKED", "PENDING", "ERROR"}
    ):
        gaps.append(
            "撤销成功但恢复复测未归档："
            + str(recovery_progress.get("note") or recovery_progress.get("state"))
        )

    # -- closure -----------------------------------------------------------
    stored_run = event_row["verification_run_id"] if event_row is not None else None
    expected_run = resolve_expected_verification_run(service, event_row, record) if event_row is not None else {
        "cycle_id": None, "run_id": None, "error": "EVENT_NOT_FOUND",
    }
    if event_row is None and change_row is not None:
        gaps.append("同库正式提案未定位到关联事件（event），无法核验关单绑定")
    ack = None
    if event_id is not None:
        try:
            ack_row = conn.execute(
                "SELECT event_id, note, acked_at, actor FROM management_event_ack WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if ack_row is not None:
                ack = {
                    "actor": ack_row["actor"], "note": ack_row["note"],
                    "acked_at": ack_row["acked_at"],
                }
        except sqlite3.Error:
            ack = None
    closeout_eligible: bool | None = None
    closeout_blockers: list[str] = []
    if event_row is not None:
        try:
            evidence = service._gain_confirmation_evidence(event_row)
        except ApiError as exc:
            closeout_eligible = False
            closeout_blockers.append(exc.message)
        except Exception as exc:  # noqa: BLE001
            closeout_eligible = False
            closeout_blockers.append(f"{type(exc).__name__}: {exc}")
        else:
            closeout_eligible = evidence is not None
            if evidence is None:
                closeout_blockers.append("旧管理库兼容路径（未装配同库正式收益确认证据）")
    expected_run_id = expected_run.get("run_id") if isinstance(expected_run, dict) else None
    stored_id = service._int_or_none(stored_run) if stored_run is not None else None
    matches = None
    if stored_id is not None and expected_run_id is not None:
        matches = stored_id == int(expected_run_id)
    event_closed = bool(event_row is not None and str(event_row["status"]) == "closed")
    if event_closed and matches is False:
        gaps.append(
            "事件已关闭但 verification_run_id 与最终锁定观察周期解析出的管理 RUN 不一致"
        )
    closure = {
        "event_id": event_id, "event_code": event_code,
        "event_status": str(event_row["status"]) if event_row is not None else None,
        "closed": event_closed,
        "closed_at": event_row["closed_at"] if event_row is not None else None,
        "stored_verification_run_id": stored_run,
        "expected_verification_run": expected_run,
        "verification_run_matches": matches,
        "expected_final_cycle_id": expected_run.get("cycle_id") if isinstance(expected_run, dict) else None,
        "ack": ack,
        "closeout_eligible": closeout_eligible,
        "closeout_blockers": closeout_blockers,
    }

    # -- archive records list (separate accounts) --------------------------
    archive_records: list[dict[str, Any]] = []
    if verdict is not None:
        archive_records.append({
            "record_type": "falsified_archive" if archive_type == "falsified" else "gain_archive",
            "kind": "evolution_archive", "source": "evolution_archive",
            "is_gain_confirmation": bool(
                archive_type == "gain_confirmed"
                and verdict.get("rollback_at") is None
                and record.rollback_status.value == "NOT_REQUIRED"
            ),
            "is_rolled_back": verdict.get("rollback_at") is not None,
            "archive_ref": verdict.get("archive_ref"), "verdict_code": archive_type,
            "reason": verdict.get("reason"),
        })
    if recovery_retest is not None:
        archive_records.append({
            "record_type": "rollback_recovery_archive", "kind": "rollback_recovery_not_gain",
            "source": "rollback_recovery_archive", "is_gain_confirmation": False,
            "is_rolled_back": True, "archive_ref": recovery_retest.get("archive_ref"),
            "verdict_code": recovery_retest.get("verdict"),
            "reason": None,
        })
    if record.status.value in {"CONFIRMED", "EXPIRED"}:
        archive_records.append({
            "record_type": "verification_record", "kind": "formal_verification",
            "source": "formal_proposal_store",
            "is_gain_confirmation": bool(
                record.status.value == "CONFIRMED"
                and verdict.get("rollback_at") is None
                and record.rollback_status.value == "NOT_REQUIRED"
            ),
            "is_rolled_back": record.rollback_status.value != "NOT_REQUIRED",
            "status": record.status.value, "archive_verdict": archive_type,
            "reason": verdict.get("reason") if verdict else None,
        })

    # -- links -------------------------------------------------------------
    management_runs = [
        item["verification_run"]["run_id"] for item in observations
        if isinstance(item.get("verification_run"), Mapping)
    ]
    if recovery_retest and isinstance(recovery_retest.get("verification_run"), Mapping):
        management_runs.append(recovery_retest["verification_run"]["run_id"])
    links = {
        "incident": event_code,
        "proposal": proposal_ref,
        "loop_id": f"#{loop_pk}" if loop_pk is not None else None,
        "loop_code": loop_code,
        "management_run_ids": management_runs,
        "report_store_run_ids": sorted({
            item["source_report_store"]["source_run_id"]
            for item in observations
            if isinstance(item.get("source_report_store"), Mapping)
            and item["source_report_store"].get("source_run_id")
        } | (
            {recovery_retest["source_report_store"].get("source_run_id")}
            if recovery_retest and isinstance(recovery_retest.get("source_report_store"), Mapping)
            and recovery_retest["source_report_store"].get("source_run_id") else set()
        )),
        "batch_ids": [item["batch_id"] for item in observations if item.get("batch_id")],
        "task_ids": [item["task_id"] for item in observations if item.get("task_id")],
        "cycle_ids": [item["cycle_id"] for item in observations],
        "implementation_receipts": [
            item["receipt_ref"] for item in implementation if item.get("receipt_ref")
        ],
        "rollback_receipts": [item["receipt_ref"] for item in receipts if item.get("receipt_ref")],
        "archive_refs": [
            item.get("archive_ref") for item in archive_records if item.get("archive_ref")
        ],
    }

    summary = {
        "status": record.status.value,
        "rollback_status": record.rollback_status.value,
        "archive_type": archive_type,
        "archive_verdict": verdict.get("verdict_code") if verdict else None,
        "archive_reason": verdict.get("reason") if verdict else None,
        "observation_cycles": len(cycles),
        "observations_recorded": sum(1 for item in observations if item["observation_recorded"]),
        "observations_comparable": sum(1 for item in observations if item["comparable"]),
        "expected_verification_run": expected_run,
        "recovery_state": recovery_progress.get("state"),
        "event_status": closure["event_status"],
        "closed": event_closed,
        "verification_run_matches": matches,
        "closeout_eligible": closeout_eligible,
    }
    return {
        "trace_version": "p0-9.v1",
        "source": "same_db_formal_store",
        "read_only": True,
        "proposal_ref": proposal_ref,
        "proposal": {
            "proposal_ref": proposal_ref, "title": proposal.proposal_id,
            "target_id": submission.target_id, "target_component": proposal.target_component,
            "target_type": proposal.proposal_type.value,
            "change_content": proposal.change_content.model_dump(mode="json"),
            "rationale": proposal.rationale, "expected_gain": proposal.expected_gain,
            "rollback_plan": proposal.rollback_plan, "risk_level": proposal.risk_level.value,
            "is_mock": submission.is_mock, "source_run_id": submission.run_id,
            "round": submission.round, "recipe_id": submission.recipe_id,
            "status": record.status.value, "rollback_status": record.rollback_status.value,
            "change_request_id": int(change_row["id"]) if change_row is not None else None,
            "event_id": event_id, "event_code": event_code,
            "loop_id": f"#{loop_pk}" if loop_pk is not None else None,
            "loop_code": loop_code,
        },
        "incident": {
            "event_id": event_id, "event_code": event_code,
            "status": str(event_row["status"]) if event_row is not None else None,
            "target_id": event_row["target_id"] if event_row is not None else None,
            "metric_code": event_row["metric_code"] if event_row is not None else None,
            "run_id": int(event_row["run_id"]) if event_row is not None and event_row["run_id"] is not None else None,
            "verification_run_id": stored_run,
            "closed_at": event_row["closed_at"] if event_row is not None else None,
        },
        "approvals": approvals,
        "implementation": {"receipts": implementation, "applied_receipt": applied_receipt},
        "measurement_plan": {
            "baseline": baseline,
            "metric_ids": metric_ids,
            "gain_policy": gain_policy,
            "observation_periods": (
                int(gain_policy["observation_periods"]) if gain_policy else None
            ),
            "locked_cycle_ids": [cycle.cycle_id for cycle in cycles],
        },
        "observations": observations,
        "verdict": verdict,
        "rollback": {
            "status": record.rollback_status.value,
            "receipts": receipts,
            "recovery_retest": recovery_retest,
            "recovery_state": recovery_progress,
            "distinction": (
                "rollback_recovery_archive 是撤销后的恢复验证归档，不是 evolution_archive "
                "收益确认；恢复复测不写入/不覆盖正式第二周期的 verification_run_id"
            ),
        },
        "closure": closure,
        "archive_records": archive_records,
        "links": links,
        "gaps": gaps,
        "summary": summary,
        "identifier_semantics": IDENTIFIER_SEMANTICS,
    }


# ---------------------------------------------------------------------------
# event closeout / original-order readback
# ---------------------------------------------------------------------------


def build_event_closeout_view(service: Any, row: Any) -> dict[str, Any] | None:
    """Event-side read model for the closeout entry (same-db formal only)."""
    try:
        formal_rows = service._formal_change_rows(row)
    except Exception:  # noqa: BLE001
        formal_rows = []
    if not formal_rows:
        return None
    traces: list[dict[str, Any]] = []
    for item in formal_rows:
        trace = build_proposal_evidence_trace(service, str(item["chg_code"]))
        if trace is not None:
            traces.append(trace)

    def rank(trace: Mapping[str, Any]) -> tuple[int, int, int]:
        summary = trace.get("summary") or {}
        archive_type = summary.get("archive_type")
        rolled_back = trace.get("proposal", {}).get("rollback_status") != "NOT_REQUIRED"
        if archive_type == "gain_confirmed" and not rolled_back:
            priority = 0
        elif summary.get("status") in {"CONFIRMED", "EXPIRED"}:
            priority = 1
        else:
            priority = 2
        status_rank = {
            "CONFIRMED": 0, "EXPIRED": 1, "VERIFYING": 2, "APPLIED": 3,
        }.get(str(summary.get("status")), 4)
        return (priority, status_rank, -int(trace.get("proposal", {}).get("change_request_id") or 0))

    primary = min(traces, key=rank) if traces else None
    event_id = int(row["id"])
    try:
        ack_row = service._connection.execute(
            "SELECT event_id, note, acked_at, actor FROM management_event_ack WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    except sqlite3.Error:
        ack_row = None
    ack = None
    if ack_row is not None:
        ack = {"actor": ack_row["actor"], "note": ack_row["note"], "acked_at": ack_row["acked_at"]}
    stored = row["verification_run_id"]
    expected = (
        primary["closure"]["expected_verification_run"] if primary is not None else None
    )
    expected_id = expected.get("run_id") if isinstance(expected, Mapping) else None
    stored_id = service._int_or_none(stored) if stored is not None else None
    matches = None
    if stored_id is not None and expected_id is not None:
        matches = stored_id == int(expected_id)
    try:
        evidence = service._gain_confirmation_evidence(row)
    except ApiError as exc:
        eligible: bool | None = False
        blockers = [exc.message]
    except Exception as exc:  # noqa: BLE001
        eligible = False
        blockers = [f"{type(exc).__name__}: {exc}"]
    else:
        eligible = evidence is not None
        blockers = [] if evidence is not None else ["旧管理库兼容路径（未装配同库正式收益确认证据）"]
    proposals = []
    for trace in traces:
        summary = trace.get("summary") or {}
        proposals.append({
            "proposal_ref": trace.get("proposal_ref"),
            "status": summary.get("status"), "rollback_status": summary.get("rollback_status"),
            "archive_type": summary.get("archive_type"),
            "archive_verdict": summary.get("archive_verdict"),
            "archive_reason": summary.get("archive_reason"),
            "recovery_state": summary.get("recovery_state"),
            "closeout_eligible": summary.get("closeout_eligible"),
            "expected_verification_run": summary.get("expected_verification_run"),
        })
    return {
        "source": "same_db_formal_store",
        "read_only": True,
        "event_code": row["event_code"], "event_status": row["status"],
        "closed_at": row["closed_at"],
        "stored_verification_run_id": stored,
        "verification_run": _run_view(service, stored) if stored_id is not None else None,
        "expected_verification_run": expected,
        "verification_run_matches": matches,
        "expected_final_cycle_id": (
            primary["closure"]["expected_final_cycle_id"] if primary is not None else None
        ),
        "closeout_eligible": eligible,
        "closeout_blockers": blockers,
        "ack": ack,
        "primary_proposal_ref": primary.get("proposal_ref") if primary is not None else None,
        "proposals": proposals,
        "archive": primary.get("verdict") if primary is not None else None,
        "rollback_recovery": (
            primary.get("rollback", {}).get("recovery_retest") if primary is not None else None
        ),
        "distinction": (
            "event.verification_run_id 只绑定正式收益确认的最终锁定观察周期；"
            "rollback_recovery_archive 单独记账，不覆盖该绑定"
        ),
    }


# ---------------------------------------------------------------------------
# evolution archive filters
# ---------------------------------------------------------------------------

_BENEFIT_VALUES = {"all", "ok", "falsified"}
_VERDICT_VALUES = {"all", "gain_confirmed", "falsified"}
_RECORD_TYPES = {
    "all", "gain_archive", "falsified_archive", "gain_rolled_back",
    "rollback_recovery_archive", "verification_record",
}
_TIME_RANGES = {"all", "today", "7d", "30d", "m30", "older"}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def parse_archive_filters(args: Mapping[str, Any]) -> dict[str, Any]:
    filters = {
        "benefit_status": _text(args.get("benefit_status")).lower() or "all",
        "verdict": _text(args.get("verdict")).lower() or "all",
        "record_type": _text(args.get("record_type")).lower() or "all",
        "proposal_ref": _text(args.get("proposal_ref") or args.get("chg_code")),
        "loop_id": _text(args.get("loop_id")),
        "event_code": _text(args.get("event_code")),
        "event_id": _text(args.get("event_id")),
        "target_id": _text(args.get("target_id") or args.get("tested_system")),
        "metric_id": _text(args.get("metric_id")),
        "time_range": _text(args.get("time_range")).lower() or "all",
        "q": _text(args.get("q") or args.get("keyword")),
    }
    if filters["benefit_status"] not in _BENEFIT_VALUES:
        raise ApiError(1002, "benefit_status 只能是 all / ok / falsified")
    if filters["verdict"] not in _VERDICT_VALUES:
        raise ApiError(1002, "verdict 只能是 all / gain_confirmed / falsified")
    if filters["record_type"] not in _RECORD_TYPES:
        raise ApiError(
            1002,
            "record_type 只能是 all / gain_archive / falsified_archive / "
            "gain_rolled_back / rollback_recovery_archive / verification_record",
        )
    if filters["time_range"] not in _TIME_RANGES:
        raise ApiError(1002, "time_range 只能是 all / today / 7d / 30d / m30 / older")
    if filters["event_id"] and not filters["event_id"].isdigit():
        raise ApiError(1002, "event_id 必须是整数")
    if len(filters["q"]) > 200:
        raise ApiError(1002, "q 不能超过 200 字符")
    benefit, verdict, record_type = (
        filters["benefit_status"], filters["verdict"], filters["record_type"],
    )
    if benefit != "all" and verdict != "all":
        if (benefit == "ok" and verdict == "falsified") or (
            benefit == "falsified" and verdict == "gain_confirmed"
        ):
            raise ApiError(1002, "benefit_status 与 verdict 冲突")
    if record_type != "all":
        archive_types = {"gain_archive", "falsified_archive", "gain_rolled_back"}
        if benefit != "all":
            allowed = {"ok": {"gain_archive"}, "falsified": {"falsified_archive"}}.get(benefit, set())
            if record_type not in allowed:
                raise ApiError(1002, "benefit_status 与 record_type 冲突")
        if verdict != "all":
            allowed = (
                {"gain_archive", "gain_rolled_back"} if verdict == "gain_confirmed"
                else {"falsified_archive"}
            )
            if record_type not in allowed:
                raise ApiError(1002, "verdict 与 record_type 冲突")
        if record_type not in archive_types and benefit != "all":
            raise ApiError(1002, "benefit_status 只适用于收益/证伪档案")
        if record_type not in archive_types and verdict != "all":
            raise ApiError(1002, "verdict 只适用于收益/证伪档案")
    elif benefit != "all":
        if verdict == "all":
            filters["verdict"] = "gain_confirmed" if benefit == "ok" else "falsified"
    return filters


def _time_matches(value: Any, time_range: str, now: datetime) -> bool:
    if time_range == "all":
        return True
    parsed = _parse_time(value)
    if parsed is None:
        return False
    if time_range == "today":
        return parsed >= now.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = now - timedelta(days=30)
    if time_range == "7d":
        cutoff = now - timedelta(days=7)
    if time_range == "older":
        return parsed < cutoff
    return parsed >= cutoff


def _common_match(
    filters: Mapping[str, Any], *, now: datetime,
    proposal_ref: Any, loop_id: Any, loop_code: Any, event_id: Any, event_code: Any,
    targets: set[str], metric_ids: set[str], timestamp: Any, haystack: str,
) -> bool:
    if filters["proposal_ref"] and _text(proposal_ref) != filters["proposal_ref"]:
        return False
    if filters["loop_id"]:
        raw = filters["loop_id"]
        loop_ok = False
        if raw.startswith("#") or raw.isdigit():
            loop_ok = _text(loop_id) == "#" + raw.lstrip("#")
        if not loop_ok and _text(loop_code) == raw:
            loop_ok = True
        if not loop_ok:
            return False
    if filters["event_code"] and _text(event_code) != filters["event_code"]:
        return False
    if filters["event_id"] and _text(event_id) != filters["event_id"]:
        return False
    if filters["target_id"] and filters["target_id"] not in targets:
        return False
    if filters["metric_id"] and filters["metric_id"] not in metric_ids:
        return False
    if not _time_matches(timestamp, filters["time_range"], now):
        return False
    if filters["q"] and filters["q"].lower() not in (haystack or "").lower():
        return False
    return True


def _record_haystack(item: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in (
        "archive_ref", "proposal_ref", "chg_code", "loop_code", "event_code",
        "path", "improvement_path", "task_id", "batch_id", "source_run_id",
        "verdict", "verdict_code", "archive_type", "reason", "status", "target_id",
    ):
        value = item.get(key)
        if value is not None:
            parts.append(str(value))
    return " ".join(parts)


def _targets_for(service: Any, event_row: Any, batch: Mapping[str, Any] | None,
                 extra: list[Any] | None = None) -> set[str]:
    targets: set[str] = set()
    if event_row is not None:
        try:
            if event_row["target_id"]:
                targets.add(str(event_row["target_id"]))
        except (KeyError, IndexError):
            pass
    if isinstance(batch, Mapping):
        scope = batch.get("scope") if isinstance(batch.get("scope"), Mapping) else {}
        if scope.get("target_id"):
            targets.add(str(scope["target_id"]))
        retest = batch.get("retest") if isinstance(batch.get("retest"), Mapping) else {}
        if retest.get("target_id"):
            targets.add(str(retest["target_id"]))
    for value in extra or []:
        if value:
            targets.add(str(value))
    return targets


def _event_row_by_id(service: Any, event_id: Any) -> Any:
    if event_id is None:
        return None
    try:
        return service._connection.execute(
            "SELECT * FROM event WHERE id = ?", (int(event_id),),
        ).fetchone()
    except (TypeError, ValueError, sqlite3.Error):
        return None


def query_evolution_archive(service: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    """Build ``/evolution/archive`` with same-order enrichment and filters."""
    limit, offset = parse_pagination(args)
    filters = parse_archive_filters(args)
    now = service._now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    conn = service._connection
    store = service._same_db_formal_reader()

    # Global statistics stay global even when a filter narrows the listing.
    total_loops = int(conn.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0])
    aggregate = conn.execute(
        "SELECT COUNT(*) AS closed, "
        "SUM(CASE WHEN verdict = 'falsified' THEN 1 ELSE 0 END) AS falsified, "
        "SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NULL "
        "THEN 1 ELSE 0 END) AS gain_archives, "
        "SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NOT NULL "
        "THEN 1 ELSE 0 END) AS rolled_back_gain, "
        "COALESCE(SUM(CASE WHEN verdict = 'gain_confirmed' AND rollback_at IS NULL "
        "THEN gain_value ELSE 0 END), 0) AS gain "
        "FROM evolution_archive"
    ).fetchone()
    total_all = int(conn.execute("SELECT COUNT(*) FROM evolution_archive").fetchone()[0])

    rows = conn.execute(
        "SELECT a.*, l.loop_code, l.level, l.trigger_desc, l.event_id, "
        "c.chg_code AS proposal_ref, c.target_name, c.title AS change_title, "
        "e.event_code, e.target_id AS event_target_id "
        "FROM evolution_archive a JOIN evolution_loop l ON l.id = a.loop_id "
        "LEFT JOIN change_request c ON c.id = a.proposal_id "
        "LEFT JOIN event e ON e.id = l.event_id "
        "ORDER BY a.closed_at DESC, a.id DESC"
    ).fetchall()

    archive_items: list[dict[str, Any]] = []
    archive_meta: dict[str, dict[str, Any]] = {}
    for row in rows:
        falsified = row["verdict"] == "falsified"
        rolled_back = row["rollback_at"] is not None
        proposal_ref = row["proposal_ref"] or (
            f"proposal-id:{row['proposal_id']}" if row["proposal_id"] is not None else None
        )
        event_row = _event_row_by_id(service, row["event_id"])
        record = None
        archive_obj = None
        plan_metric_ids: list[str] = []
        if store is not None and row["proposal_ref"]:
            try:
                record = store.get(str(row["proposal_ref"]))
                archive_obj = store.get_archive(str(row["proposal_ref"]))
                if record is not None:
                    plan, _cycles = _plan_and_cycles(record)
                    if plan is not None:
                        plan_metric_ids = list(plan.metric_ids)
            except Exception:  # noqa: BLE001 - archive list stays readable
                record = None
                archive_obj = None
        verdict_detail = ((archive_obj.verdict.detail or {}) if archive_obj is not None else {})
        expected = None
        if record is not None and event_row is not None:
            expected = resolve_expected_verification_run(service, event_row, record)
        targets = _targets_for(
            service, event_row, None,
            extra=[row["improvement_path"], str(row["improvement_path"] or "").split(".")[0]],
        )
        item = {
            "record_type": "falsified_archive" if falsified else "gain_archive",
            "kind": "evolution_archive",
            "is_gain_confirmation": not falsified and not rolled_back,
            "is_rolled_back": rolled_back,
            "source": "evolution_archive",
            "archive_ref": (
                getattr(archive_obj, "archive_ref", None)
                if archive_obj is not None
                else (proposal_ref.replace("proposal:", "evolution-archive:", 1) if proposal_ref else None)
            ),
            "proposal_ref": row["proposal_ref"],
            "loop_id": f"#{row['loop_id']}", "loop_code": row["loop_code"],
            "event_id": int(row["event_id"]) if row["event_id"] is not None else None,
            "event_code": row["event_code"],
            "target_id": row["event_target_id"],
            "archive_type": row["verdict"], "verdict_code": row["verdict"],
            "verdict": "收益成立" if row["verdict"] == "gain_confirmed" else "收益失效",
            "reason": verdict_detail.get("reason"),
            "decision_kind": verdict_detail.get("decision_kind"),
            "comparisons": verdict_detail.get("comparisons"),
            "observation_refs": verdict_detail.get("observation_refs"),
            "verdict_event_ref": getattr(archive_obj.verdict, "event_ref", None) if archive_obj is not None else None,
            "path": row["improvement_path"], "improvement_path": row["improvement_path"],
            "gain_pp": row["gain_value"], "gain_unit": row["gain_unit"],
            "gain_empty_reason": "falsified_no_valid_gain" if falsified else None,
            "gain_note": "已证伪 · 无有效收益，收益字段按契约留空" if falsified else None,
            "observation_start": row["observation_start"], "observation_end": row["observation_end"],
            "closed_at": row["closed_at"], "rollback_at": row["rollback_at"],
            "proposal_id": row["proposal_id"],
            "metric_ids": plan_metric_ids,
            "expected_verification_run": expected,
            "final_cycle_id": expected.get("cycle_id") if isinstance(expected, Mapping) else None,
            "verification_run_id": (
                expected.get("run_id") if isinstance(expected, Mapping) and expected.get("run_id") else None
            ),
            "record_group": "evolution_archive",
        }
        archive_items.append(item)
        archive_meta[str(row["id"])] = {
            "targets": targets, "metric_ids": set(plan_metric_ids),
            "timestamp": row["closed_at"], "haystack": _record_haystack(item),
            "verdict": row["verdict"], "rolled_back": rolled_back,
            "record_type": item["record_type"],
        }

    recovery_entries, _recovery_total = service._rollback_recovery_entries()
    recovery_meta: list[dict[str, Any]] = []
    for entry in recovery_entries:
        event_row = _event_row_by_id(service, entry.get("event_id"))
        batch = entry.get("batch") if isinstance(entry.get("batch"), Mapping) else {}
        request_id = ((batch.get("retest") or {}).get("request_id")) if isinstance(
            batch.get("retest"), Mapping) else None
        source = source_report_store_for(service, request_id=request_id, batch=batch) if batch else None
        verification_run = None
        verification_run_error = None
        if batch and event_row is not None:
            try:
                binding = service._bind_observation_batch(
                    event_row, batch, cycle_id=str(entry.get("cycle_id") or ""),
                )
            except ApiError as exc:
                verification_run_error = exc.message
            except Exception as exc:  # noqa: BLE001
                verification_run_error = f"{type(exc).__name__}: {exc}"
            else:
                verification_run = _run_view(service, binding["run_id"], binding=binding)
        targets = _targets_for(service, event_row, batch)
        metric_ids = set(_batch_metric_ids(batch))
        entry.update({
            "event_id": entry.get("event_id", int(event_row["id"]) if event_row is not None else None),
            "event_code": entry.get("event_code") or (event_row["event_code"] if event_row is not None else None),
            "target_id": entry.get("target_id") or (event_row["target_id"] if event_row is not None else None),
            "archive_type": "rollback_recovery_archive",
            "record_group": "rollback_recovery_archive",
            "metric_ids": sorted(metric_ids),
            "source_report_store": source,
            "verification_run": verification_run,
            "verification_run_error": verification_run_error,
            "is_gain_confirmation": False,
        })
        recovery_meta.append({
            "entry": entry, "targets": targets, "metric_ids": metric_ids,
            "timestamp": entry.get("archived_at"), "haystack": _record_haystack(entry),
            "raw_timestamp": entry.get("archived_at"),
        })

    verification_entries, _verification_total = service._formal_verification_entries()
    verification_meta: list[dict[str, Any]] = []
    for entry in verification_entries:
        event_row = _event_row_by_id(service, entry.get("event_id"))
        targets = set()
        if event_row is not None and event_row["target_id"]:
            targets.add(str(event_row["target_id"]))
        for batch in entry.get("observation_batches") or []:
            if isinstance(batch, Mapping) and batch.get("scope"):
                scope = batch.get("scope") if isinstance(batch.get("scope"), Mapping) else {}
                if scope.get("target_id"):
                    targets.add(str(scope["target_id"]))
        metric_ids: set[str] = set()
        for batch in [
            *(entry.get("observation_batches") or []),
            *(entry.get("recovery_batches") or []),
        ]:
            metric_ids |= set(_batch_metric_ids(batch))
        verification_meta.append({
            "entry": entry, "targets": targets, "metric_ids": metric_ids,
            "timestamp": entry.get("closed_at"), "haystack": _record_haystack(entry),
        })

    record_type = filters["record_type"]
    benefit = filters["benefit_status"]
    archive_only = (
        record_type != "all" and record_type not in {
            "rollback_recovery_archive", "verification_record",
        }
    ) or (record_type == "all" and (benefit != "all" or filters["verdict"] != "all"))

    def archive_allowed(meta: Mapping[str, Any]) -> bool:
        if record_type == "gain_archive":
            return meta["verdict"] == "gain_confirmed" and not meta["rolled_back"]
        if record_type == "gain_rolled_back":
            return meta["verdict"] == "gain_confirmed" and meta["rolled_back"]
        if record_type == "falsified_archive":
            return meta["verdict"] == "falsified"
        if record_type in {"rollback_recovery_archive", "verification_record"}:
            return False
        # record_type == all
        verdict = filters["verdict"]
        if verdict == "gain_confirmed" and meta["verdict"] != "gain_confirmed":
            return False
        if verdict == "falsified" and meta["verdict"] != "falsified":
            return False
        if benefit == "ok" and not (meta["verdict"] == "gain_confirmed" and not meta["rolled_back"]):
            return False
        if benefit == "falsified" and meta["verdict"] != "falsified":
            return False
        return True

    # Row id is a safer key than proposal_id for the allow check.
    filtered_items: list[dict[str, Any]] = []
    for row_index, item in enumerate(archive_items):
        meta = archive_meta.get(str(rows[row_index]["id"]))
        if meta is None or not archive_allowed(meta):
            continue
        if _common_match(
            filters, now=now,
            proposal_ref=item.get("proposal_ref"), loop_id=item.get("loop_id"),
            loop_code=item.get("loop_code"), event_id=item.get("event_id"),
            event_code=item.get("event_code"), targets=meta["targets"],
            metric_ids=meta["metric_ids"], timestamp=meta["timestamp"],
            haystack=meta["haystack"],
        ):
            filtered_items.append(item)

    allow_recovery = record_type in {"all", "rollback_recovery_archive"} and not archive_only
    filtered_recovery: list[dict[str, Any]] = []
    if allow_recovery:
        for meta in recovery_meta:
            if _common_match(
                filters, now=now,
                proposal_ref=meta["entry"].get("proposal_ref"),
                loop_id=meta["entry"].get("loop_id"),
                loop_code=meta["entry"].get("loop_code"),
                event_id=meta["entry"].get("event_id"),
                event_code=meta["entry"].get("event_code"),
                targets=meta["targets"], metric_ids=meta["metric_ids"],
                timestamp=meta["timestamp"], haystack=meta["haystack"],
            ):
                filtered_recovery.append(meta["entry"])

    allow_verification = record_type in {"all", "verification_record"} and not archive_only
    filtered_verification: list[dict[str, Any]] = []
    if allow_verification:
        for meta in verification_meta:
            entry = meta["entry"]
            if filters["verdict"] != "all" and str(entry.get("archive_verdict") or "") != filters["verdict"]:
                continue
            if filters["benefit_status"] == "ok" and not entry.get("is_gain_confirmation"):
                continue
            if filters["benefit_status"] == "falsified" and str(entry.get("archive_verdict") or "") != "falsified":
                continue
            if _common_match(
                filters, now=now,
                proposal_ref=entry.get("proposal_ref"), loop_id=entry.get("loop_id"),
                loop_code=entry.get("loop_code"), event_id=entry.get("event_id"),
                event_code=entry.get("event_code"), targets=meta["targets"],
                metric_ids=meta["metric_ids"], timestamp=meta["timestamp"],
                haystack=meta["haystack"],
            ):
                filtered_verification.append(entry)

    combined: list[tuple[datetime, int, int, dict[str, Any]]] = []
    for order, item in enumerate(filtered_items):
        combined.append((_parse_time(item.get("closed_at")) or datetime.min.replace(tzinfo=timezone.utc), 0, order, item))
    for order, entry in enumerate(filtered_recovery):
        combined.append((_parse_time(entry.get("archived_at")) or datetime.min.replace(tzinfo=timezone.utc), 1, order, entry))
    for order, entry in enumerate(filtered_verification):
        combined.append((_parse_time(entry.get("closed_at")) or datetime.min.replace(tzinfo=timezone.utc), 2, order, entry))
    combined.sort(key=lambda item: (item[0], -item[1], -item[2]), reverse=True)
    records_all = [dict(item[3], record_group=item[3].get("record_group")) for item in combined]

    running_rows = conn.execute(
        "SELECT r.* FROM run r JOIN management_run_meta m ON m.run_id = r.id "
        "WHERE m.deleted_at IS NULL AND r.status IN ('queued','running') "
        "ORDER BY r.created_at DESC, r.id DESC LIMIT 20"
    ).fetchall()
    running_tasks = []
    for row in running_rows:
        total_cases = int(row["metric_total"] or 0)
        done_cases = int(row["metric_done"] or 0)
        eta = row["eta_seconds"]
        running_tasks.append({
            "type": row["level"],
            "name": f"{row['adapter_name_snapshot']} · {row['run_code']}",
            "progress": f"{done_cases}/{total_cases}",
            "eta": f"{eta} 秒" if eta is not None else None,
        })

    return {
        "summary": {
            "scope": "global_unfiltered",
            "scope_note": "全局聚合统计，不受当前筛选条件与分页影响",
            "total_loops": total_loops,
            "closed": int(aggregate["closed"] or 0),
            "falsified": int(aggregate["falsified"] or 0),
            "cumulative_gain_pp": round(float(aggregate["gain"] or 0), 4),
            "gain_archives": int(aggregate["gain_archives"] or 0),
            "falsified_archives": int(aggregate["falsified"] or 0),
            "rolled_back_gain_archives": int(aggregate["rolled_back_gain"] or 0),
            "archive_total": total_all,
            "rollback_recovery_archives": _recovery_total,
            "verification_records": _verification_total,
        },
        "items": filtered_items[offset:offset + limit],
        "rollback_recovery_archives": filtered_recovery[offset:offset + limit],
        "verification_records": filtered_verification[offset:offset + limit],
        "records": records_all[offset:offset + limit],
        "records_total": len(records_all),
        "running_tasks": running_tasks,
        "total": len(filtered_items),
        "limit": limit,
        "offset": offset,
        "filters": filters,
        "filtered": {
            "archive": len(filtered_items),
            "rollback_recovery_archives": len(filtered_recovery),
            "verification_records": len(filtered_verification),
            "records": len(records_all),
            "mode": (
                "archive_only" if archive_only and record_type == "all"
                else ("category" if record_type != "all" else "all")
            ),
        },
    }
