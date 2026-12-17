import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Lock
from types import SimpleNamespace
from typing import Literal

import pytest

from openkb_eval.core.models import DatasetRef, MetricResultStatus, ProposalStatus, ProposalType, RollbackStatus
from openkb_eval.evolve import config_executor, proposal_lifecycle, proposal_verification
from openkb_eval.evolve.config_executor import JsonConfigExecutor
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime, RollbackOutcome
from openkb_eval.evolve.proposal_lifecycle import (
    ApprovalDecision,
    ImplementationReceipt,
    ImplementationRequest,
    ProposalLifecycleError,
    RollbackReceipt,
    RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.evolve.verification_metric import (
    GainThreshold,
    VerificationCycle,
    VerificationGainPolicy,
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)

from .test_handoff_proposal import _submission


class OfflineHost:
    def __init__(self) -> None:
        self.now = utcnow()
        self.version = "v2"
        self.fail_undo = False
        self.uncertain_after_execution = False
        self.observed_value: float | None = None
        self.rollbacks: list[RollbackRequest] = []
        self.receipts: dict[str, RollbackReceipt] = {}
        self.retests: list[VerificationRequest] = []
        self.baseline = VerificationMetricBatch(
            task_id="source-task",
            batch_id="source-batch",
            scope=VerificationScope(
                target_id="target", adapter_id="adapter", track="mock",
                datasets=(DatasetRef(dataset_id="d", dataset_version="v1"),),
                sampling_ref="sample",
            ),
            system_version="v1",
            measured_at=self.now - timedelta(seconds=1),
            metrics=(VerificationMetricResult(
                metric_id="recall", metric_version="v1", unit="rate", status=MetricResultStatus.MEASURABLE,
                value=0.6, sample_size=40, result_ref="mock://baseline/recall",
            ),),
            is_mock=True,
        )
        self._lock = Lock()

    def approval_role(self, actor_id: str, source: ProposalSubmission) -> str | None:
        return {"reviewer": "quality", "ops": "operations"}.get(actor_id)

    def authorize_executor(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "executor" and source.target_id == "target"

    def authorize_verification(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id in ("reviewer", "scheduler") and source.target_id == "target"

    def authorize_judgment(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "reviewer" and source.target_id == "target"

    def authorize_request(self, request: RollbackRequest, source: ProposalSubmission) -> bool:
        return (
            self.authorize_executor(request.executor_id, source)
            and request.authorization_ref == "local-authority" and request.target_component == "search"
        )

    def authorize_rollback(self, actor_id: str, source: ProposalSubmission, receipt: RollbackReceipt) -> bool:
        return (
            self.authorize_executor(actor_id, source) and receipt.authorization_ref == "local-authority"
        )

    def implementation(self, request: ImplementationRequest) -> ImplementationReceipt:
        return ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref="implementation-receipt", status="APPLIED",
            before_version="v1", after_version="v2", effective_at=self.now,
        )

    def execute_rollback(self, request: RollbackRequest) -> RollbackReceipt:
        self.rollbacks.append(request)
        assert self.version == request.before_version
        if not self.fail_undo:
            self.version = request.restore_version
        receipt = RollbackReceipt(
            implementation_event_ref=request.implementation_event_ref,
            authorization_ref=request.authorization_ref, receipt_ref=f"receipt:{request.request_id}",
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            status="FAILED" if self.fail_undo else "SUCCEEDED",
            before_version=request.before_version, after_version=None if self.fail_undo else self.version,
            executed_at=self.now, reason="offline write failed" if self.fail_undo else None,
            request_id=request.request_id,
        )
        self.receipts[request.request_id] = receipt
        if self.uncertain_after_execution:
            raise TimeoutError("offline receipt delivery timeout")
        return receipt

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None:
        return self.receipts.get(request.request_id)

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch:
        assert (task_id, batch_id) == (self.baseline.task_id, self.baseline.batch_id)
        return self.baseline

    def submit_retest(self, request: VerificationRequest) -> str:
        with self._lock:
            self.retests.append(request)
        return f"task:{request.binding.request_id}"

    def lookup_retest(self, request: VerificationRequest) -> VerificationMetricBatch:
        metrics = self.baseline.metrics
        if self.observed_value is not None and request.system_version == "v2":
            metrics = (metrics[0].model_copy(update={"value": self.observed_value}),)
        return self.baseline.model_copy(update={
            "task_id": request.task_id, "batch_id": f"batch:{request.binding.request_id}",
            "system_version": self.version, "measured_at": self.now, "retest": request.binding,
            "metrics": metrics,
        })

    def runtime(self, path: Path, *, metric_ready: bool = True) -> EvolutionRuntime:
        return EvolutionRuntime(
            path, authorization=self, lookup_implementation=self.implementation,
            metric=self if metric_ready else None, required_signatures=2,
            rollback=self, authorize_rollback_request=self.authorize_request,
            rollback_retest_actor="scheduler",
        )


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> OfflineHost:
    host = OfflineHost()
    monkeypatch.setattr(proposal_lifecycle, "utcnow", lambda: host.now)
    monkeypatch.setattr(proposal_verification, "utcnow", lambda: host.now)
    monkeypatch.setattr(config_executor, "utcnow", lambda: host.now)
    return host


def _apply(runtime: EvolutionRuntime, *, freeze: bool = True) -> str:
    queued = runtime.proposal_store.enqueue([_submission()])[0].record
    assert queued is not None
    proposal_ref = queued.proposal_ref
    lifecycle = runtime.lifecycle
    first = lifecycle.record_approval(proposal_ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
    assert first.record.status is ProposalStatus.PENDING
    lifecycle.record_approval(proposal_ref, actor_id="ops", decision=ApprovalDecision.APPROVE)
    lifecycle.register_implementation_request(proposal_ref, actor_id="executor", request_id="apply")
    applied = lifecycle.refresh_implementation(proposal_ref, actor_id="executor", request_id="apply")
    assert applied.record.status is ProposalStatus.APPLIED
    if freeze:
        _freeze(runtime, proposal_ref)
    return proposal_ref


def _freeze(
    runtime: EvolutionRuntime, proposal_ref: str, *, policy: VerificationGainPolicy | None = None,
) -> None:
    runtime.verification.freeze_plan(
        proposal_ref, actor_id="reviewer", baseline_task_id="source-task",
        baseline_batch_id="source-batch", metric_ids=["recall"], gain_policy=policy,
    )


def _undo(runtime: EvolutionRuntime, proposal_ref: str) -> RollbackOutcome:
    return runtime.request_rollback(
        proposal_ref, actor_id="executor", request_id="undo", authorization_ref="local-authority",
    )


def test_rollback_restores_target_then_dispatches_once_using_locked_baseline(
    tmp_path: Path, host: OfflineHost,
) -> None:
    db = tmp_path / "run.sqlite"
    with host.runtime(db) as runtime:
        proposal_ref = _apply(runtime)
        outcome = _undo(runtime, proposal_ref)
        assert outcome.rollback.record.status is ProposalStatus.APPLIED
        assert outcome.rollback.record.rollback_status is RollbackStatus.SUCCEEDED
        assert len(host.rollbacks) == len(host.retests) == 1
        assert host.version == "v1"
        assert outcome.retest and outcome.retest.task_id and outcome.retest_error_code is None
        assert outcome.retest.scope == host.baseline.scope
        assert outcome.retest.system_version == "v1"
        assert (outcome.retest.source_task_id, outcome.retest.source_batch_id) == ("source-task", "source-batch")
        host.now += timedelta(seconds=1)
        observation = runtime.verification.refresh_retest(
            proposal_ref, actor_id="scheduler", cycle_id=outcome.retest.binding.cycle_id,
        )
        assert observation.event.detail["issues"] == []
        assert observation.event.detail["batch"]["retest"]["request_id"] == outcome.retest.binding.request_id

    with host.runtime(db) as runtime:
        replay = runtime.record_rollback_receipt(proposal_ref, actor_id="executor", receipt=host.receipts["undo"])
        assert not replay.rollback.created
        assert replay.rollback.event == outcome.rollback.event and replay.retest == outcome.retest
        assert _undo(runtime, proposal_ref) == replay
        history = runtime.trace_run("SIM").proposals[0].record.history
        assert sum(event.event_type == "VERIFICATION" and event.detail["phase"] == "REQUEST" for event in history) == 1
        assert len(host.rollbacks) == len(host.retests) == 1


@pytest.mark.parametrize("drift", [False, True, "before_apply"])
def test_bound_config_executor_checks_versions_and_recovers_receipts(tmp_path, host, drift):
    config = tmp_path / "retrieval.json"
    initial = {"setting": "one", "unrelated": 42}
    config.write_text(json.dumps(initial), encoding="utf-8")
    executor = JsonConfigExecutor(
        config, "target", "search", ProposalType.RETRIEVAL_CONFIG, frozenset({"setting"}), is_mock=True,
    )
    host.baseline = host.baseline.model_copy(update={"system_version": executor.current_version()})

    def reopen():
        return EvolutionRuntime(
            tmp_path / "run.sqlite", authorization=host, config_executor=executor, metric=host,
            required_signatures=2, authorize_rollback_request=host.authorize_request,
            rollback_retest_actor="scheduler",
        )

    with reopen() as runtime:
        ref = runtime.proposal_store.enqueue([_submission()])[0].record.proposal_ref
        runtime.lifecycle.record_approval(ref, actor_id="reviewer", decision=ApprovalDecision.APPROVE)
        with pytest.raises(ProposalLifecycleError):
            runtime.apply_config(ref, actor_id="executor", request_id="apply")
        runtime.lifecycle.record_approval(ref, actor_id="ops", decision=ApprovalDecision.APPROVE)
        _freeze(runtime, ref)
        if drift == "before_apply":
            config.write_text(json.dumps({**initial, "unrelated": 43}), encoding="utf-8")
            refused = runtime.apply_config(ref, actor_id="executor", request_id="stale")
            assert refused.event.detail["status"] == "FAILED"
            assert refused.record.status is ProposalStatus.APPROVED
            assert json.loads(config.read_text()) == {**initial, "unrelated": 43}
            assert not host.retests
            return
        applied = runtime.apply_config(ref, actor_id="executor", request_id="apply")
        assert applied.record.status is ProposalStatus.APPLIED
        assert json.loads(config.read_text()) == {**initial, "setting": "two"}
        if drift:
            config.write_text(json.dumps({**initial, "unrelated": 43}), encoding="utf-8")
        result = _undo(runtime, ref)
        assert result.rollback.record.rollback_status is (
            RollbackStatus.FAILED if drift else RollbackStatus.SUCCEEDED
        )
    with reopen() as runtime:
        assert _undo(runtime, ref).rollback.event == result.rollback.event
        assert len(host.retests) == (0 if drift else 1)
        assert json.loads(config.read_text()) == ({**initial, "unrelated": 43} if drift else initial)


@pytest.mark.parametrize(("periods", "gain", "automatic"), [(2, 0.8, False), (3, 0.5, True), (2, 0.5, False)])
def test_scheduler_uses_frozen_settings_across_restarts(tmp_path, host, periods, gain, automatic):
    db = tmp_path / "schedule.sqlite"
    settings = SimpleNamespace(
        observation_periods=periods, on_gain_missed="mark_ineffective", auto_rollback=automatic,
    )
    with host.runtime(db) as runtime:
        ref = _apply(runtime, freeze=False)
        runtime.verification.freeze_from_settings(
            ref, actor_id="reviewer", baseline_task_id="source-task", baseline_batch_id="source-batch",
            settings=settings, thresholds=[GainThreshold(metric_id="recall", direction="increase", min_delta=0.1)],
        )
    settings.observation_periods = 9
    settings.auto_rollback = not automatic
    host.observed_value = gain
    options = dict(scheduler_id="scheduler", reviewer_id="reviewer", period=timedelta(days=1),
                   rollback_actor_id="executor", rollback_authorization_ref="local-authority")
    for index in range(periods):
        with host.runtime(db) as runtime:
            assert runtime.advance_verification(ref, **options) is None
            assert runtime.advance_verification(ref, **options) is None
            assert len(host.retests) == index + 1
        host.now += timedelta(days=1)
    with host.runtime(db) as runtime:
        outcome = runtime.advance_verification(ref, **options)
        assert outcome.verdict.record.status is (ProposalStatus.CONFIRMED if gain == 0.8 else ProposalStatus.EXPIRED)
        assert len(outcome.verdict.event.detail["comparisons"]) == periods
        assert bool(outcome.rollback) == automatic
        runtime.advance_verification(ref, **options)
        assert len(host.retests) == periods + int(automatic)
        assert len(host.rollbacks) == int(automatic)


def test_rollback_followup_windows_reuse_original_plan_after_restart(tmp_path: Path, host: OfflineHost) -> None:
    db = tmp_path / "periods.sqlite"
    with host.runtime(db) as runtime:
        ref = _apply(runtime)
        undo = _undo(runtime, ref)
        options = dict(rollback_ref=undo.rollback.event.event_ref, actor_id="scheduler", reviewer_id="reviewer")
        for _ in range(2):
            assert runtime.verification.advance_rollback(ref, **options) is None
        assert len(host.retests) == 1
    with host.runtime(db) as runtime:
        host.now += timedelta(days=1)
        assert runtime.verification.advance_rollback(ref, **options) is None
        assert len(host.retests) == 2
        assert all(req.source_task_id == "source-task" and req.source_batch_id == "source-batch"
                   and req.system_version == "v1" for req in host.retests)
        host.now += timedelta(days=1)
        review = runtime.verification.advance_rollback(ref, **options)
        assert review and review.created and review.record.status is ProposalStatus.APPLIED
        assert len(review.event.detail["observation_refs"]) == 2
        assert all(row["delta"] == "0.0" for row in review.event.detail["comparisons"])
        assert not runtime.verification.advance_rollback(ref, **options).created
        assert _undo(runtime, ref).retest == undo.retest and len(host.retests) == 2


def test_denied_rollback_and_failed_receipt_do_not_dispatch_retest(tmp_path: Path, host: OfflineHost) -> None:
    with host.runtime(tmp_path / "run.sqlite") as runtime:
        proposal_ref = _apply(runtime)
        with pytest.raises(ProposalLifecycleError) as denied:
            runtime.request_rollback(
                proposal_ref, actor_id="reviewer", request_id="undo", authorization_ref="local-authority",
            )
        assert denied.value.error_code == "ROLLBACK_FORBIDDEN"
        assert host.rollbacks == [] and host.retests == []
        host.fail_undo = True
        outcome = _undo(runtime, proposal_ref)
        assert outcome.rollback.record.rollback_status is RollbackStatus.FAILED
        assert host.version == "v2"
        assert outcome.retest is None
        replay = runtime.record_rollback_receipt(proposal_ref, actor_id="executor", receipt=host.receipts["undo"])
        assert not replay.rollback.created and replay.retest is None
        assert len(host.rollbacks) == 1 and host.retests == []


@pytest.mark.parametrize(
    ("baseline_ready", "error"),
    [(True, "METRIC_SUBMISSION_UNAVAILABLE"), (False, "VERIFICATION_PLAN_REQUIRED")],
)
def test_success_is_retained_and_replay_can_dispatch_after_recovery(
    tmp_path: Path, host: OfflineHost, baseline_ready: bool, error: str,
) -> None:
    db = tmp_path / "run.sqlite"
    with host.runtime(db) as runtime:
        proposal_ref = _apply(runtime, freeze=baseline_ready)
    with host.runtime(db, metric_ready=not baseline_ready) as runtime:
        outcome = _undo(runtime, proposal_ref)
        assert outcome.rollback.record.rollback_status is RollbackStatus.SUCCEEDED
        assert outcome.retest_error_code == error
        assert host.retests == []
    with host.runtime(db) as runtime:
        if not baseline_ready:
            _freeze(runtime, proposal_ref)
        outcome = _undo(runtime, proposal_ref)
        assert not outcome.rollback.created and outcome.retest and outcome.retest.task_id
        assert len(host.rollbacks) == len(host.retests) == 1


def test_uncertain_execution_and_concurrent_receipt_replay_share_one_retest(tmp_path: Path, host: OfflineHost) -> None:
    db = tmp_path / "run.sqlite"
    host.uncertain_after_execution = True
    with host.runtime(db) as runtime:
        proposal_ref = _apply(runtime)
        waiting = _undo(runtime, proposal_ref)
        assert waiting.rollback.record.rollback_status is RollbackStatus.IN_PROGRESS
        assert len(host.rollbacks) == 1 and host.retests == []

    ready = Barrier(2, timeout=10)

    def deliver(index: int) -> RollbackOutcome:
        with host.runtime(db) as runtime:
            ready.wait()
            if index:
                # 重放执行请求走已受理请求的回执查询。
                return _undo(runtime, proposal_ref)
            return runtime.record_rollback_receipt(proposal_ref, actor_id="executor", receipt=host.receipts["undo"])

    with ThreadPoolExecutor(max_workers=2) as threads:
        first, second = threads.map(deliver, range(2))
    assert first.rollback.event == second.rollback.event
    assert first.retest and second.retest and first.retest.binding == second.retest.binding
    assert len(host.rollbacks) == len(host.retests) == 1


@pytest.mark.parametrize(
    ("direction", "observations", "auto_rollback", "expected"),
    [
        ("increase", (0.7, 0.72), False, ProposalStatus.CONFIRMED),
        ("decrease", (0.50, 0.45), True, ProposalStatus.CONFIRMED),
        ("increase", (0.74, 0.63), False, ProposalStatus.EXPIRED),
        ("increase", (0.73, 0.65, 0.74), True, ProposalStatus.EXPIRED),
    ],
)
def test_gain_policy_uses_each_closed_period_and_only_dispatches_authorized_rollback(
    tmp_path: Path, host: OfflineHost, direction: Literal["increase", "decrease"], observations: tuple[float, ...],
    auto_rollback: bool, expected: ProposalStatus,
) -> None:
    with host.runtime(tmp_path / "run.sqlite") as runtime:
        proposal_ref = _apply(runtime, freeze=False)
        policy = VerificationGainPolicy(
            thresholds=(GainThreshold(metric_id="recall", direction=direction, min_delta=0.1),),
            observation_periods=len(observations), auto_rollback=auto_rollback,
        )
        _freeze(runtime, proposal_ref, policy=policy)
        cycles = [
            VerificationCycle(
                cycle_id=f"cycle-{index}", starts_at=host.now + timedelta(seconds=index),
                ends_at=host.now + timedelta(seconds=index + 1),
            )
            for index in range(len(observations))
        ]
        if len(cycles) > 2:
            with pytest.raises(ProposalLifecycleError) as incomplete:
                runtime.verification.start_verification(proposal_ref, actor_id="scheduler", cycles=cycles[:2])
            assert incomplete.value.error_code == "VERIFICATION_CYCLE_INVALID"
        runtime.verification.start_verification(proposal_ref, actor_id="scheduler", cycles=cycles)
        for observed, cycle in zip(observations, cycles):
            host.observed_value = observed
            host.now = cycle.starts_at
            runtime.verification.request_retest(proposal_ref, actor_id="scheduler", cycle_id=cycle.cycle_id)
            runtime.verification.refresh_retest(proposal_ref, actor_id="scheduler", cycle_id=cycle.cycle_id)
        with pytest.raises(ProposalLifecycleError) as open_window:
            runtime.evaluate_gain(proposal_ref, actor_id="reviewer")
        assert open_window.value.error_code == "VERIFICATION_WINDOW_OPEN"
        host.now = cycles[-1].ends_at

        outcome = runtime.evaluate_gain(proposal_ref, actor_id="reviewer")
        assert outcome.verdict.record.status is expected
        assert outcome.verdict.event.detail["decision_kind"] == "AUTO_GAIN"
        assert len(outcome.verdict.event.detail["comparisons"]) == len(cycles)
        assert len(host.retests) == len(cycles) and host.rollbacks == []
        archive = runtime.proposal_store.get_archive(proposal_ref)
        assert archive and archive.verdict == outcome.verdict.event

        rerun = runtime.evaluate_gain(
            proposal_ref, actor_id="reviewer",
            rollback_actor_id="executor", rollback_authorization_ref="local-authority",
        )
        assert not rerun.verdict.created
        if expected is ProposalStatus.EXPIRED and auto_rollback:
            assert outcome.rollback_error_code == "ROLLBACK_AUTHORIZATION_REQUIRED"
            assert rerun.rollback and rerun.rollback.retest and rerun.rollback.retest.task_id
            assert len(host.rollbacks) == 1 and len(host.retests) == len(cycles) + 1
            replay = runtime.evaluate_gain(
                proposal_ref, actor_id="reviewer",
                rollback_actor_id="executor", rollback_authorization_ref="local-authority",
            )
            assert replay.rollback and replay.rollback.retest == rerun.rollback.retest
            assert len(host.rollbacks) == 1 and len(host.retests) == len(cycles) + 1
        else:
            assert outcome.rollback_error_code is None and rerun.rollback is None
            assert host.rollbacks == [] and len(host.retests) == len(cycles)
