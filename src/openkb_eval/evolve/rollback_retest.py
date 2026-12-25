"""W3 retest coordinator: rollback recovery and post-apply gain observation.

A real metric provider implements:
    baseline(record) -> VerificationMetricBatch
    submit(request) -> task_id
    lookup(request) -> VerificationMetricBatch | None

The coordinator reuses ProposalVerificationService (real plan/cycle/task/result
events).  It has two deliberately separate jobs:

* ``after_revoke`` freezes a rollback-recovery plan from the baseline, submits
  exactly one retest for the successful rollback receipt, polls to a comparable
  terminal observation and records ``rollback_recovery_archive`` (never
  ``gain_confirmed``);
* ``start_gain_observation`` / ``advance_gain_observation`` drive the
  post-apply, two-period gain window (``VERIFYING`` → ``CONFIRMED/EXPIRED``)
  and record the real ``evolution_archive``.  These methods are only usable
  when the locked plan carries a ``gain_policy``.

The two paths share the real provider, but their archives remain separate.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Protocol
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openkb_eval.agent_core.models import ProposalStatus
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError, RollbackStatus
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import (
    VerificationGainPolicy,
    VerificationMetricBatch,
    VerificationRequest,
)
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
                 max_polls: int = 10,
                 gain_policy: VerificationGainPolicy | None = None,
                 gain_period: timedelta = timedelta(hours=1),
                 gain_actor_id: str | None = None,
                 authorize_verification: Callable[[str, Any], bool] | None = None,
                 authorize_judgment: Callable[[str, Any], bool] | None = None,
                 auto_sync_reports: bool = False) -> None:
        self.store = store
        self.provider = provider
        self.actor_id = actor_id
        self.window = window
        self.metric_ids = metric_ids
        self.max_polls = max_polls
        self.gain_policy = gain_policy
        self.gain_period = gain_period
        self.gain_actor_id = gain_actor_id or actor_id
        self._authorize_verification = authorize_verification or (
            lambda actor, _sub: actor in {self.actor_id, self.gain_actor_id}
        )
        self._authorize_judgment = authorize_judgment or (
            lambda actor, _sub: actor in {self.actor_id, self.gain_actor_id}
        )
        # When enabled, every successfully observed report-store batch is
        # synchronised into the same management DB before the observation is
        # consumed by lifecycle/closeout.  This makes the automatic request
        # path self-contained (no manual copy/sync step).
        self.auto_sync_reports = bool(auto_sync_reports)
        self.report_syncs: list[dict[str, Any]] = []
        self.verification = ProposalVerificationService(
            store,
            authorize_verification=lambda actor, sub: self._authorize_verification(actor, sub),
            authorize_judgment=lambda actor, sub: self._authorize_judgment(actor, sub),
            read_baseline=self.provider.read_baseline,
            submit_retest=self._submit, lookup_retest=self._lookup,
            before_submit=lambda _request: self._persist(),
        )

    def set_gain_authorizers(
        self,
        *,
        authorize_verification: Callable[[str, Any], bool] | None = None,
        authorize_judgment: Callable[[str, Any], bool] | None = None,
    ) -> None:
        """Install host authorization for manual gain verification/verdict.

        The automatic scheduler identity is always allowed by the host callback
        passed from ``formal_server``; manual verdicts are gated by the roster.
        """
        if authorize_verification is not None:
            self._authorize_verification = authorize_verification
        if authorize_judgment is not None:
            self._authorize_judgment = authorize_judgment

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
        batch = self.provider.lookup(request)
        if batch is not None:
            self._sync_report(request, batch)
        return batch

    def _sync_report(
        self, request: VerificationRequest, batch: VerificationMetricBatch,
    ) -> dict[str, Any] | None:
        """Idempotently project this request's report store into management DB.

        The source batch stays untouched.  Only the locked-scope report store
        under this request's deterministic directory is read; the shared
        ``eval/report_store.db`` is never used as a retest source.
        """
        if not self.auto_sync_reports:
            return None
        connection = getattr(self.store, "connection", None)
        if connection is None:
            connection = getattr(self.store, "_conn", None)
        path_for = getattr(self.provider, "report_store_path_for", None)
        if connection is None or not callable(path_for):
            raise ProposalLifecycleError(
                "REPORT_SYNC_FAILED",
                "自动同步管理库缺少管理连接或 provider 报告路径；拒绝无关联的观察记录",
            )
        report_store = path_for(request.binding.request_id)
        if not Path(report_store).is_file():
            raise ProposalLifecycleError(
                "REPORT_SYNC_FAILED",
                f"自动同步找不到本请求的独立报告库：{report_store}；不会改用共享库",
            )
        identity: dict[str, Any] | None = None
        identity_reader = getattr(self.provider, "ledger_identity", None)
        if callable(identity_reader):
            identity = identity_reader(request.binding.request_id)
            if identity is None:
                raise ProposalLifecycleError(
                    "REPORT_SYNC_FAILED",
                    "自动同步缺少本请求的账本绑定；拒绝把报告库中的某个批次当作目标",
                )
            if (
                str(identity.get("task_id") or "") != str(batch.task_id)
                or str(identity.get("batch_id") or "") != str(batch.batch_id)
            ):
                raise ProposalLifecycleError(
                    "REPORT_SYNC_FAILED",
                    "自动同步选中的批次与账本锁定的 task/batch 不一致；拒绝按其他批次推进",
                )
        from openkb_eval.agent_sync import sync_latest_runs

        cycle_id = request.binding.cycle_id
        purpose = (
            "gain_observation" if cycle_id.startswith("observation-")
            else "rollback_recovery" if cycle_id.startswith("rollback:")
            else "retest"
        )
        context = {
            "request_id": request.binding.request_id,
            "task_id": batch.task_id,
            "batch_id": batch.batch_id,
            "run_id": (identity or {}).get("run_id"),
            "proposal_ref": request.binding.proposal_ref,
            "cycle_id": cycle_id,
            "purpose": purpose,
            "source_report_store": str(report_store),
        }
        try:
            summary = sync_latest_runs(connection, report_store, context=context)
        except Exception as exc:  # noqa: BLE001 - fail closed before observation
            raise ProposalLifecycleError(
                "REPORT_SYNC_FAILED",
                f"本请求报告库同步管理库失败：{type(exc).__name__}: {exc}",
            ) from exc
        target_synced = bool(summary.get("target_synced", True))
        state = str(summary.get("state") or ("complete" if target_synced else "failed"))
        sync_record = {
            "request_id": request.binding.request_id,
            "task_id": batch.task_id,
            "batch_id": batch.batch_id,
            "report_store": str(report_store),
            "summary": dict(summary),
            "target_synced": target_synced,
            "state": state,
            "reports": {
                "inserted": int(summary.get("reports", 0)),
                "skipped": int(summary.get("reports_skipped", 0)),
                "errors": int(summary.get("report_errors", 0)),
                "out_of_scope": int(summary.get("reports_out_of_scope", 0)),
            },
            "at": datetime.now(timezone.utc).isoformat(),
        }
        self.report_syncs.append(sync_record)
        if not target_synced:
            problems = summary.get("errors_detail") or summary.get("conflicts_detail") or []
            raise ProposalLifecycleError(
                "REPORT_SYNC_FAILED",
                "本请求报告库的目标批次未成功投影到管理库："
                f"state={state} errors={summary.get('errors')} "
                f"conflicts={summary.get('conflicts')} "
                f"details={str(problems[:3])[:400]}；拒绝以未同步的观察推进",
            )
        return summary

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
            gain_policy=self.gain_policy,
        )
        self._persist()

    # -- post-apply gain verification --------------------------------------

    def _gain_record(self, proposal_ref: str) -> Any:
        record = self.store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "提案不存在")
        return record

    def _ensure_gain_plan(self, proposal_ref: str) -> Any:
        """Create a policy-bearing plan on first start, or validate an existing one."""
        from openkb_eval.evolve.proposal_verification import _plan

        record = self._gain_record(proposal_ref)
        try:
            _, plan = _plan(record)
        except ProposalLifecycleError:
            plan = None
        if plan is None:
            if self.gain_policy is None:
                raise ProposalLifecycleError(
                    "VERIFICATION_GAIN_POLICY_REQUIRED",
                    "未配置收益策略 gain_policy，不能启动收益观察",
                )
            self.ensure_plan(proposal_ref)
            self._persist()
            record = self._gain_record(proposal_ref)
            _, plan = _plan(record)
        if plan.gain_policy is None:
            raise ProposalLifecycleError(
                "VERIFICATION_GAIN_POLICY_REQUIRED",
                "锁定的验证方案没有收益策略 gain_policy，不能推进收益观察或自动判定",
            )
        if plan.baseline is None:
            raise ProposalLifecycleError(
                "VERIFICATION_PLAN_INVALID", "锁定的验证方案缺少基线",
            )
        return record

    def _gain_summary(self, proposal_ref: str) -> dict[str, Any]:
        record = self._gain_record(proposal_ref)
        events = [event for event in record.later_events if event.event_type == "VERIFICATION"]
        cycles = next(
            (
                event.detail.get("cycles") or []
                for event in events
                if (event.detail or {}).get("phase") == "START"
            ),
            [],
        )
        observations = [
            {
                "cycle_id": (event.detail or {}).get("cycle_id"),
                "batch_id": ((event.detail or {}).get("batch") or {}).get("batch_id"),
                "issues": list((event.detail or {}).get("issues") or []),
                "event_ref": event.event_ref,
            }
            for event in events
            if (event.detail or {}).get("phase") == "OBSERVATION"
        ]
        summary: dict[str, Any] = {
            "proposal_ref": proposal_ref,
            "status": record.status.value,
            "rollback_status": record.rollback_status.value,
            "cycles": cycles,
            "observations": observations,
        }
        if record.status in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            archive = self.store.get_archive(proposal_ref)
            if archive is not None:
                detail = archive.verdict.detail or {}
                summary.update({
                    "state": "ARCHIVED",
                    "archive": {
                        "archive_ref": archive.archive_ref,
                        "verdict": archive.verdict.resulting_status,
                        "reason": detail.get("reason"),
                        "comparisons": detail.get("comparisons"),
                        "decision_kind": detail.get("decision_kind"),
                        "verdict_event_ref": archive.verdict.event_ref,
                    },
                })
                return summary
        summary["state"] = "PENDING"
        return summary

    def gain_status(self, proposal_ref: str) -> dict[str, Any]:
        """Read-only gain-verification state derived from durable events/archive."""
        return self._gain_summary(proposal_ref)

    def _finish_gain(self, proposal_ref: str) -> dict[str, Any]:
        record = self._gain_record(proposal_ref)
        if record.status not in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            self.verification.evaluate_gain(proposal_ref, actor_id=self.gain_actor_id)
            self._persist()
        return self._gain_summary(proposal_ref)

    def start_gain_observation(self, proposal_ref: str) -> dict[str, Any]:
        """Start the locked two-period gain window after a real APPLIED receipt."""
        record = self._gain_record(proposal_ref)
        if record.status in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            return self._gain_summary(proposal_ref)
        if record.rollback_status is not RollbackStatus.NOT_REQUIRED:
            raise ProposalLifecycleError(
                "CHANGE_ROLLBACK_STARTED", "撤销已发起，不能再启动或推进收益观察",
            )
        if record.status not in {ProposalStatus.APPLIED, ProposalStatus.VERIFYING}:
            raise ProposalLifecycleError(
                "PROPOSAL_STATE_CONFLICT", "只有已生效（APPLIED）或验证中（VERIFYING）的提案可启动收益观察",
            )
        self._ensure_gain_plan(proposal_ref)
        done = self.verification.advance_cycles(
            proposal_ref, actor_id=self.gain_actor_id, period=self.gain_period,
        )
        self._persist()
        if done:
            return self._finish_gain(proposal_ref)
        return self._gain_summary(proposal_ref)

    def advance_gain_observation(self, proposal_ref: str) -> dict[str, Any]:
        """Drive one idempotent scheduler tick: dispatch/poll cycles, then judge."""
        record = self._gain_record(proposal_ref)
        if record.status in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            return self._gain_summary(proposal_ref)
        if record.rollback_status is not RollbackStatus.NOT_REQUIRED:
            raise ProposalLifecycleError(
                "CHANGE_ROLLBACK_STARTED", "撤销已发起，不能再推进收益观察",
            )
        if record.status not in {ProposalStatus.APPLIED, ProposalStatus.VERIFYING}:
            raise ProposalLifecycleError(
                "PROPOSAL_STATE_CONFLICT", "只有已生效（APPLIED）或验证中（VERIFYING）的提案可推进收益观察",
            )
        self._ensure_gain_plan(proposal_ref)
        done = self.verification.advance_cycles(
            proposal_ref, actor_id=self.gain_actor_id, period=self.gain_period,
        )
        self._persist()
        if done:
            return self._finish_gain(proposal_ref)
        return self._gain_summary(proposal_ref)

    def record_gain_verdict(
        self, proposal_ref: str, *, actor_id: str, verdict: ProposalStatus | str, reason: str,
    ) -> dict[str, Any]:
        """Authorized manual fallback after both comparable periods have closed."""
        if isinstance(verdict, str):
            raw = verdict.strip().upper()
            if raw in {"CONFIRMED", "GAIN_CONFIRMED"}:
                verdict = ProposalStatus.CONFIRMED
            elif raw in {"EXPIRED", "FALSIFIED"}:
                verdict = ProposalStatus.EXPIRED
            else:
                raise ProposalLifecycleError(
                    "VERIFICATION_VERDICT_INVALID", "收益判定只能是 CONFIRMED 或 EXPIRED",
                )
        if verdict not in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            raise ProposalLifecycleError(
                "VERIFICATION_VERDICT_INVALID", "收益判定只能是 CONFIRMED 或 EXPIRED",
            )
        record = self._gain_record(proposal_ref)
        if record.status in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            summary = self._gain_summary(proposal_ref)
            archive = summary.get("archive") or {}
            if archive.get("verdict") != verdict.value:
                raise ProposalLifecycleError(
                    "VERIFICATION_VERDICT_CONFLICT", "本提案已有不同的收益判定",
                )
            return summary
        self._ensure_gain_plan(proposal_ref)
        self.verification.record_verdict(
            proposal_ref, actor_id=actor_id, verdict=verdict, reason=reason,
        )
        self._persist()
        return self._gain_summary(proposal_ref)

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


def parse_gain_settings(
    cfg: Mapping[str, Any],
) -> tuple[VerificationGainPolicy | None, timedelta, str]:
    """Read the optional gain-observation block from a retest config.

    ``gain_policy`` is intentionally optional so existing rollback-only configs
    keep working; a gain start without a policy fails closed in the coordinator.
    """
    raw_policy = cfg.get("gain_policy")
    policy: VerificationGainPolicy | None = None
    if raw_policy is not None:
        try:
            policy = VerificationGainPolicy.model_validate(raw_policy)
        except Exception as exc:  # noqa: BLE001 - convert config errors to a clear ValueError
            raise ValueError(f"gain_policy 配置无效：{exc}") from exc
    raw_period = cfg.get("gain_period_s", cfg.get("window_s", 3600))
    try:
        period = timedelta(seconds=float(raw_period))
    except (TypeError, ValueError) as exc:
        raise ValueError("gain_period_s 必须为正数秒") from exc
    if period <= timedelta():
        raise ValueError("gain_period_s 必须大于 0")
    actor = str(cfg.get("gain_actor_id") or "scheduler").strip() or "scheduler"
    return policy, period, actor


__all__ = [
    "RetestMetricProvider", "HttpRollbackRetestProvider", "RollbackRetestCoordinator",
    "parse_gain_settings",
]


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
