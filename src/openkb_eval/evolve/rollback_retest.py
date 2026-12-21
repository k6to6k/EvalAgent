"""W3 rollback-recovery retest coordinator.

A real metric provider implements:
    baseline(record) -> VerificationMetricBatch
    submit(request) -> task_id
    lookup(request) -> VerificationMetricBatch | None

The coordinator reuses ProposalVerificationService (real plan/cycle/task/result
events), freezes a rollback-recovery plan from the baseline, submits exactly one
retest for the successful rollback receipt, polls to a comparable terminal
observation and records a separate rollback-recovery archive (never "gain confirmed").
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Protocol
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openkb_eval.evolve.proposal_lifecycle import RollbackStatus
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import VerificationMetricBatch, VerificationRequest
from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric


_PENDING_OBSERVATION_ISSUES = frozenset({
    "RESULT_PENDING", "SUBMISSION_UNKNOWN", "RESULT_QUERY_UNKNOWN",
})


class RetestMetricProvider(Protocol):
    def baseline(self, record: Any) -> VerificationMetricBatch: ...
    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None: ...
    def submit(self, request: VerificationRequest) -> str | None: ...
    def lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None: ...


class HttpRollbackRetestProvider:
    """Adapter from the existing real HTTP verification metric client to this protocol."""

    def __init__(self, metric: HttpVerificationMetric, *, baseline_task_id: str,
                 baseline_batch_id: str) -> None:
        self.metric = metric
        self.baseline_task_id = baseline_task_id
        self.baseline_batch_id = baseline_batch_id

    def baseline(self, record: Any) -> VerificationMetricBatch:
        batch = self.read_baseline(self.baseline_task_id, self.baseline_batch_id)
        if batch is None:
            raise ValueError("真实指标服务未返回原基线批次")
        return batch

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None:
        return self.metric.read_baseline(task_id, batch_id)

    def submit(self, request: VerificationRequest) -> str | None:
        return self.metric.submit_retest(request)

    def lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        return self.metric.lookup_retest(request)


class RollbackRetestCoordinator:
    def __init__(self, store: Any, provider: RetestMetricProvider, *, actor_id: str = "executor",
                 window: timedelta = timedelta(hours=1), metric_ids: tuple[str, ...] | None = None,
                 max_polls: int = 10) -> None:
        self.store = store
        self.provider = provider
        self.actor_id = actor_id
        self.window = window
        self.metric_ids = metric_ids
        self.max_polls = max_polls
        self.verification = ProposalVerificationService(
            store, authorize_verification=lambda actor, _sub: actor == actor_id,
            authorize_judgment=lambda actor, _sub: actor == actor_id,
            read_baseline=self.provider.read_baseline,
            submit_retest=self._submit, lookup_retest=self._lookup,
            before_submit=lambda _request: self._persist(),
        )

    def _persist(self) -> None:
        """Persist orchestration checkpoints on host-owned SQLite connections.

        FormalProposalStore emits lifecycle events inside savepoints and leaves
        commit ownership to its host.  The automatic retest worker is itself a
        durable host step: each accepted plan/submission/observation/archive
        must survive a process restart without duplicating the request.
        """
        connection = getattr(self.store, "connection", None)
        if connection is None:
            connection = getattr(self.store, "_conn", None)
        if connection is not None and connection.in_transaction:
            connection.commit()

    def _submit(self, request: VerificationRequest) -> str | None:
        return self.provider.submit(request)

    def _lookup(self, request: VerificationRequest) -> VerificationMetricBatch | None:
        return self.provider.lookup(request)

    def ensure_plan(self, proposal_ref: str) -> None:
        record = self.store.get(proposal_ref)
        if record is None:
            raise ValueError("提案不存在")
        if any(e.event_type == "VERIFICATION" and (e.detail or {}).get("phase") == "PLAN"
               for e in record.later_events):
            return
        discovered = self.provider.baseline(record)
        baseline = self.provider.read_baseline(discovered.task_id, discovered.batch_id)
        if baseline is None:
            raise ValueError("真实指标服务未返回原基线批次")
        metrics = self.metric_ids or tuple(m.metric_id for m in baseline.metrics)
        self.verification.freeze_plan(
            proposal_ref, actor_id=self.actor_id, baseline_task_id=baseline.task_id,
            baseline_batch_id=baseline.batch_id, metric_ids=metrics,
        )
        self._persist()

    def after_revoke(self, proposal_ref: str, *, reason: str | None = None) -> dict[str, Any]:
        record = self.store.get(proposal_ref)
        if record is None:
            raise ValueError("提案不存在")
        rollback = next((e for e in reversed(record.later_events)
                         if e.event_type == "ROLLBACK" and e.detail
                         and e.detail.get("rollback_status") == RollbackStatus.SUCCEEDED.value), None)
        reader = getattr(self.store, "get_rollback_recovery", None)
        existing = reader(proposal_ref) if callable(reader) else None
        if existing is not None and (
            rollback is None or existing.get("rollback_ref") in (None, rollback.event_ref)
        ):
            # An already archived recovery is immutable history.  Replaying a
            # revoke/retest/restart must not query or relaunch the provider and
            # must not rewrite locators after a directory relocation.
            return {"status": "ROLLED_BACK_ARCHIVED", "task_id": existing.get("task_id"),
                    "cycle_id": existing.get("cycle_id"), "archive": existing, "replayed": True}
        if rollback is None:
            raise ValueError("需要已成功登记的撤销回执")
        blocked = self._existing_blocked_observation(record, rollback.event_ref)
        if blocked is not None:
            # The rollback-recovery request is immutable and its cycle has
            # already produced a terminal non-comparable batch.  Replaying a
            # manual retry must be an explicit 409, not a second provider call
            # or a misleading 200 "dispatched".
            event, issues, batch = blocked
            return {
                "status": "RETEST_BLOCKED",
                "task_id": (batch.get("task_id") if isinstance(batch, dict) else None)
                or (event.detail or {}).get("task_id"),
                "cycle_id": (event.detail or {}).get("cycle_id"),
                "issues": list(issues),
                "reason": "复测终态不可比（未归档）：" + ", ".join(str(x) for x in issues),
                "event": self._event_view(event),
            }
        self.ensure_plan(proposal_ref)
        try:
            request = self.verification.request_rollback_retest(
                proposal_ref, actor_id=self.actor_id, rollback_ref=rollback.event_ref,
                window=self.window, reason=reason,
            )
        except Exception:
            # The REQUEST/TASK or SUBMISSION_UNKNOWN observation written before a
            # provider error is durable progress; keep it for restart recovery.
            self._persist()
            raise
        self._persist()
        cycle_id = request.cycle.cycle_id
        last = None
        for _ in range(self.max_polls):
            result = self.verification.refresh_retest(
                proposal_ref, actor_id=self.actor_id, cycle_id=cycle_id,
            )
            self._persist()
            last = result.event
            detail = last.detail or {}
            batch = detail.get("batch")
            issues = detail.get("issues") or []
            if detail.get("cycle_id") == cycle_id:
                # A concrete terminal observation that is not comparable (for
                # example reportable=false -> UNCERTAIN) can never become
                # comparable by polling the same request again.  Returning
                # RETEST_PENDING here would make revoke/manual retest look
                # like slow progress forever and hide the boundary failure.
                terminal_issue = (
                    isinstance(batch, dict) and bool(issues)
                ) or (
                    batch is None and any(
                        str(issue) not in _PENDING_OBSERVATION_ISSUES for issue in issues
                    )
                )
                if terminal_issue:
                    batch_task = batch.get("task_id") if isinstance(batch, dict) else None
                    return {
                        "status": "RETEST_BLOCKED",
                        "task_id": batch_task or request.task_id,
                        "cycle_id": cycle_id,
                        "issues": list(issues),
                        "reason": "复测终态不可比（未归档）：" + ", ".join(str(x) for x in issues),
                        "event": self._event_view(last),
                    }
            recorded_task = self._recorded_task_id(result.record, cycle_id)
            if (
                detail.get("cycle_id") == cycle_id
                and detail.get("request_id") == request.binding.request_id
                and detail.get("issues") == []
                and isinstance(batch, dict)
                and batch.get("task_id")
                and batch.get("task_id") != request.source_task_id
                and (request.task_id is None or batch.get("task_id") == request.task_id)
                and (recorded_task is None or batch.get("task_id") == recorded_task)
                and (batch.get("retest") or {}).get("request_id") == request.binding.request_id
            ):
                archive = self.store.record_rollback_closeout(
                    proposal_ref, cycle_id=cycle_id, rollback_ref=rollback.event_ref,
                    batch=batch, source_run_id=self._source_run_id(batch),
                )
                self._persist()
                return {"status": "ROLLED_BACK_ARCHIVED", "task_id": batch["task_id"],
                        "cycle_id": cycle_id, "archive": archive,
                        "event": self._event_view(last)}
        return {"status": "RETEST_PENDING", "task_id": request.task_id,
                "cycle_id": cycle_id,
                "event": self._event_view(last) if last is not None else None}

    @staticmethod
    def _recorded_task_id(record: Any, cycle_id: str) -> str | None:
        """Return the task id already durably bound to this cycle, if any."""
        for event in reversed(record.later_events):
            detail = event.detail or {}
            if (
                event.event_type == "VERIFICATION"
                and detail.get("phase") == "TASK"
                and detail.get("cycle_id") == cycle_id
                and detail.get("task_id")
            ):
                return str(detail["task_id"])
        return None

    @staticmethod
    def _existing_blocked_observation(
        record: Any, rollback_ref: str | None = None,
    ) -> tuple[Any, list[str], dict[str, Any] | None] | None:
        """Return an already-recorded terminal non-comparable rollback observation.

        Only observations belonging to the current rollback receipt's cycle
        (``rollback:<rollback_ref>`` or its follow-up windows) are considered,
        so a terminal result from a different receipt can never suppress a new
        recovery retest.
        """
        for event in reversed(record.later_events):
            detail = event.detail or {}
            if event.event_type != "VERIFICATION" or detail.get("phase") != "OBSERVATION":
                continue
            cycle_id = str(detail.get("cycle_id") or "")
            if rollback_ref is None:
                if not cycle_id.startswith("rollback:"):
                    continue
            else:
                first_cycle = f"rollback:{rollback_ref}"
                if cycle_id != first_cycle and not cycle_id.startswith(first_cycle + ":"):
                    continue
            batch = detail.get("batch")
            issues = [str(item) for item in (detail.get("issues") or [])]
            if isinstance(batch, dict) and issues:
                return event, issues, batch
            if batch is None and any(
                issue not in _PENDING_OBSERVATION_ISSUES for issue in issues
            ):
                return event, issues, None
        return None

    @staticmethod
    def _event_view(event: Any) -> dict[str, Any]:
        detail = event.detail or {}
        batch = detail.get("batch") or {}
        return {
            "event_ref": event.event_ref, "occurred_at": event.occurred_at.isoformat(),
            "phase": detail.get("phase"), "cycle_id": detail.get("cycle_id"),
            "issues": detail.get("issues"), "batch_id": batch.get("batch_id"),
            "task_id": batch.get("task_id"),
        }

    @staticmethod
    def _source_run_id(batch: dict[str, Any]) -> str | None:
        """Extract the real RUN id carried by a report-store result locator."""
        if batch.get("_source_run_id"):
            return str(batch["_source_run_id"])
        for metric in batch.get("metrics") or []:
            ref = metric.get("result_ref") if isinstance(metric, dict) else None
            if not isinstance(ref, str) or not ref.startswith("report-store://"):
                continue
            run_id = (parse_qs(urlsplit(ref).query).get("run") or [None])[0]
            if isinstance(run_id, str) and run_id:
                return run_id
        return None

    def recover_pending(self) -> list[dict[str, Any]]:
        """Resume every successful rollback whose recovery retest is unfinished."""
        records = self.store.list_all() if hasattr(self.store, "list_all") else ()
        results: list[dict[str, Any]] = []
        for record in records:
            rollback = next((
                event for event in reversed(record.later_events)
                if event.event_type == "ROLLBACK" and event.detail
                and event.detail.get("rollback_status") == RollbackStatus.SUCCEEDED.value
            ), None)
            if rollback is None:
                continue
            reader = getattr(self.store, "get_rollback_recovery", None)
            if callable(reader) and reader(record.proposal_ref) is not None:
                continue
            try:
                outcome = self.after_revoke(
                    record.proposal_ref, reason="服务重启：恢复未完成的撤销后自动复测",
                )
                results.append({"proposal_ref": record.proposal_ref, **outcome})
            except Exception as exc:
                self._persist()
                results.append({
                    "proposal_ref": record.proposal_ref, "status": "RETEST_ERROR",
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return results


__all__ = ["RetestMetricProvider", "HttpRollbackRetestProvider", "RollbackRetestCoordinator"]


def build_retest_coordinator(store: Any, config_path: str | Path, *,
                             actor_id: str = "executor") -> RollbackRetestCoordinator:
    """Build either the HTTP or report-store/real-runner provider from config."""
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    kind = str(cfg.get("kind") or "http").strip()
    if kind == "report_store_runner":
        from openkb_eval.evolve.report_store_retest import build_report_store_retest_coordinator
        return build_report_store_retest_coordinator(store, config_path, actor_id=actor_id)
    if kind == "http":
        from openkb_eval.evolve.tools.metric_http import build_http_retest_coordinator
        return build_http_retest_coordinator(store, config_path, actor_id=actor_id)
    raise ValueError(f"未知的真实复测配置类型：{kind}")


__all__.append("build_retest_coordinator")
