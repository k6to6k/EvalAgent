"""qjh 第一、二批合并回归：收益策略、配置执行端、复测 HTTP 与生命周期撤销登记。"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.core.models import (
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    MetricResultStatus,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    TriggerLevel,
)
from openkb_eval.evolve.config_executor import JsonConfigExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationReceipt,
    ProposalLifecycleError,
    ProposalLifecycleService,
    RollbackReceipt,
    RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalLifecycleEvent, ProposalRecord, ProposalSubmission
from openkb_eval.evolve.proposal_verification import (
    ProposalVerificationService,
    _request,
)
from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric
from openkb_eval.evolve.verification_metric import (
    GainThreshold,
    RetestBinding,
    VerificationCycle,
    VerificationGainPolicy,
    VerificationMetricBatch,
    VerificationRequest,
    VerificationScope,
)
from openkb_eval.core.models import DatasetRef


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _submission(*, is_mock: bool = True, proposer: str = "EvalAgent") -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-QJH-1",
        round=1,
        target_id="SYS-1",
        recipe_id="RCP-1",
        is_mock=is_mock,
        proposal=ChangeProposal(
            proposal_id="PROP-1",
            incident_ref="INC-1",
            attribution_ref="ATTR-1",
            proposal_type=ProposalType.RETRIEVAL_CONFIG,
            target_component="retrieval",
            change_content=ChangeContent(before={"top_k": 5}, after={"top_k": 8}),
            rationale="召回下降",
            evidence_chain=["EV-1"],
            expected_gain="+5pp",
            rollback_plan="恢复 top_k=5",
            risk_level=RiskLevel.MEDIUM,
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-1", source=EvidenceSource.METRIC_RESULT,
                locator="file:///tmp/ev1.json", supports="召回", produced_by_step=1,
            ),
        ),
    )


class _FakeStore:
    """只实现生命周期与验证服务用到的最小存储接口。"""

    def __init__(self, record: ProposalRecord) -> None:
        self.record = record
        self.events: list[ProposalLifecycleEvent] = []

    def get(self, proposal_ref: str) -> ProposalRecord | None:
        return self.record if self.record.proposal_ref == proposal_ref else None

    def _append_lifecycle_event(self, proposal_ref: str, decide):
        record = self.get(proposal_ref)
        if record is None:
            return None
        event = decide(record)
        existing = next((item for item in record.history if item == event), None)
        if existing is not None:
            from openkb_eval.evolve.proposal_store import ProposalEventResult
            return ProposalEventResult(record, existing, created=False)
        if event.proposal_ref != proposal_ref or event.prior_status != record.status.value:
            raise AssertionError("event status mismatch")
        updated = replace(record, later_events=(*record.later_events, event))
        self.record = updated
        self.events.append(event)
        from openkb_eval.evolve.proposal_store import ProposalEventResult
        return ProposalEventResult(updated, event, created=True)


def _event(record, event_type, actor, resulting, detail, when=None, prior=None):
    return ProposalLifecycleEvent(
        event_ref=f"proposal-event:{event_type}-{len(record.later_events)}",
        proposal_ref=record.proposal_ref,
        occurred_at=when or _now(),
        event_type=event_type,
        actor=actor,
        prior_status=prior or record.status.value,
        resulting_status=resulting,
        detail=detail,
    )


def _scope() -> VerificationScope:
    return VerificationScope(
        target_id="SYS-1",
        adapter_id="ADP-1",
        track="PRIVATE",
        datasets=(DatasetRef(dataset_id="QA-D2", dataset_version="v1"),),
        sampling_ref="first:count=1:seed=13",
    )


def _batch(
    *, task_id: str, batch_id: str, value: float, measured_at: datetime,
    system_version: str, status: str = "completed", metrics: tuple[str, ...] = ("recall_cross_domain",),
    retest: RetestBinding | None = None,
) -> VerificationMetricBatch:
    return VerificationMetricBatch.model_validate({
        "task_id": task_id,
        "batch_id": batch_id,
        "scope": _scope().model_dump(mode="json"),
        "system_version": system_version,
        "measured_at": measured_at.isoformat(),
        "metrics": [
            {
                "metric_id": metric_id,
                "metric_version": "reg:score",
                "unit": "ratio",
                "status": MetricResultStatus.MEASURABLE.value,
                "value": value,
                "sample_size": 10,
                "result_ref": (
                    f"metrics/{metric_id}/detail?tested_system=SYS-1&task_id={task_id}"
                    f"&adapter_id=ADP-1&dataset_id=QA-D2#batch_id={batch_id}&dataset_version=v1"
                ),
                "dataset_id": "QA-D2",
                "ci_lower": 0.1,
                "ci_upper": 0.9,
            }
            for metric_id in metrics
        ],
        "is_mock": True,
        "retest": retest.model_dump(mode="json") if retest else None,
    })


def _applied_record(*, status: ProposalStatus = ProposalStatus.APPLIED) -> ProposalRecord:
    submission = _submission()
    base_ref = "proposal:test"
    queued = ProposalLifecycleEvent(
        event_ref="proposal-event:queued", proposal_ref=base_ref,
        occurred_at=_now() - timedelta(hours=5), event_type="QUEUED_FOR_APPROVAL",
        actor="EvalAgent", prior_status="PENDING", resulting_status="PENDING",
    )
    record = ProposalRecord(proposal_ref=base_ref, submission=submission, event=queued)
    approved_at = _now() - timedelta(hours=4)
    applied_at = _now() - timedelta(hours=3)
    receipt = ImplementationReceipt(
        proposal_ref=base_ref, request_id="req-1", executor_id="exec-1",
        target_id="SYS-1", target_component="retrieval", is_mock=True,
        receipt_ref="config-1", status="APPLIED",
        before_version="sha256:before", after_version="sha256:after",
        effective_at=applied_at,
    )
    approval = _event(
        record, "APPROVAL", "alice", ProposalStatus.APPROVED.value,
        {"role": "first", "decision": "APPROVE", "reason": None}, when=approved_at,
        prior=ProposalStatus.PENDING.value,
    )
    record = replace(record, later_events=(approval,))
    implementation = _event(
        record, "IMPLEMENTATION", "exec-1", ProposalStatus.APPLIED.value,
        {"request_id": "req-1", "status": "APPLIED", "receipt": receipt.model_dump(mode="json")},
        when=applied_at, prior=ProposalStatus.APPROVED.value,
    )
    record = replace(record, later_events=(approval, implementation))
    if status is ProposalStatus.APPLIED:
        return record
    # 加一条验证方案与两周期，落到 VERIFYING 或最终态
    baseline = _batch(
        task_id="SRC-T", batch_id="SRC-B", value=0.6,
        measured_at=applied_at - timedelta(hours=1), system_version="sha256:before",
    )
    policy = VerificationGainPolicy(
        thresholds=(GainThreshold(metric_id="recall_cross_domain", direction="increase", min_delta=0.05),),
        observation_periods=2, on_gain_missed="mark_ineffective", auto_rollback=False,
    )
    plan_event = _event(
        record, "VERIFICATION", "alice", ProposalStatus.APPLIED.value,
        {"phase": "PLAN", "plan": {"baseline": baseline.model_dump(mode="json"),
                                   "metric_ids": ["recall_cross_domain"],
                                   "gain_policy": policy.model_dump(mode="json")}},
        when=applied_at + timedelta(minutes=1), prior=ProposalStatus.APPLIED.value,
    )
    record = replace(record, later_events=(approval, implementation, plan_event))
    now = _now()
    cycles = (
        VerificationCycle(cycle_id="c1", starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1)),
        VerificationCycle(cycle_id="c2", starts_at=now - timedelta(hours=1), ends_at=now - timedelta(minutes=30)),
    )
    start_event = _event(
        record, "VERIFICATION", "alice", ProposalStatus.VERIFYING.value,
        {"phase": "START", "cycles": [c.model_dump(mode="json") for c in cycles]},
        when=now - timedelta(hours=2), prior=ProposalStatus.APPLIED.value,
    )
    record = replace(record, later_events=(*record.later_events, start_event))
    observations = []
    for cycle, value in zip(cycles, (0.70, 0.72)):
        request_id = f"retest:{cycle.cycle_id}"
        request_event = _event(
            record, "VERIFICATION", "alice", ProposalStatus.VERIFYING.value,
            {"phase": "REQUEST", "cycle_id": cycle.cycle_id, "request_id": request_id},
            when=cycle.starts_at + timedelta(seconds=1), prior=ProposalStatus.VERIFYING.value,
        )
        record = replace(record, later_events=(*record.later_events, request_event))
        binding = RetestBinding(proposal_ref=record.proposal_ref, cycle_id=cycle.cycle_id, request_id=request_id)
        measured = cycle.starts_at + timedelta(minutes=5)
        batch = _batch(
            task_id=f"T-{cycle.cycle_id}", batch_id=f"B-{cycle.cycle_id}", value=value,
            measured_at=measured, system_version="sha256:after", retest=binding,
        )
        obs = _event(
            record, "VERIFICATION", "alice", ProposalStatus.VERIFYING.value,
            {"phase": "OBSERVATION", "cycle_id": cycle.cycle_id, "request_id": request_id,
             "batch": batch.model_dump(mode="json"), "issues": []},
            when=measured, prior=ProposalStatus.VERIFYING.value,
        )
        record = replace(record, later_events=(*record.later_events, obs))
        observations.append(obs)
    if status is ProposalStatus.VERIFYING:
        return record
    verdict = _event(
        record, "VERIFICATION", "alice", status.value,
        {"phase": "VERDICT", "reason": "人工判定", "plan_ref": plan_event.event_ref,
         "implementation_ref": implementation.event_ref,
         "observation_refs": [obs.event_ref for obs in observations]},
        when=now - timedelta(minutes=10), prior=ProposalStatus.VERIFYING.value,
    )
    return replace(record, later_events=(*record.later_events, verdict))


def test_gain_policy_requires_unique_thresholds_and_maps_settings() -> None:
    class Settings:
        observation_periods = 2
        on_gain_missed = "mark_ineffective"
        auto_rollback = False

    policy = VerificationGainPolicy.from_settings(
        Settings(), (GainThreshold(metric_id="ndcg", direction="increase", min_delta=0.01),)
    )
    assert policy.observation_periods == 2 and policy.auto_rollback is False
    with pytest.raises(ValueError):
        VerificationGainPolicy(
            thresholds=(
                GainThreshold(metric_id="ndcg", direction="increase", min_delta=0.01),
                GainThreshold(metric_id="ndcg", direction="decrease", min_delta=0.02),
            )
        )


def test_register_rollback_request_and_receipt_idempotency() -> None:
    record = _applied_record()
    store = _FakeStore(record)
    seen: list[RollbackRequest] = []
    authorized: list[RollbackReceipt] = []

    def authorize_request(request: RollbackRequest, _submission) -> bool:
        seen.append(request)
        return request.authorization_ref == "auth-1"

    def authorize_receipt(_actor, _submission, receipt: RollbackReceipt) -> bool:
        authorized.append(receipt)
        return receipt.authorization_ref == "auth-1"

    service = ProposalLifecycleService(
        store, authorize_rollback=authorize_receipt,
        authorize_rollback_request=authorize_request,
    )
    registered = service.register_rollback_request(
        record.proposal_ref, actor_id="alice", request_id="rb-1", authorization_ref="auth-1",
    )
    assert registered.created and store.record.rollback_status.value == "IN_PROGRESS"
    assert seen[0].implementation_event_ref == record.later_events[-1].event_ref
    assert seen[0].restore_version == "sha256:before"
    replay = service.register_rollback_request(
        record.proposal_ref, actor_id="alice", request_id="rb-1", authorization_ref="auth-1",
    )
    assert replay.created is False
    receipt = RollbackReceipt(
        implementation_event_ref=seen[0].implementation_event_ref,
        authorization_ref="auth-1", receipt_ref="config-rb-1", executor_id="alice",
        target_id="SYS-1", target_component="retrieval", is_mock=True,
        status="SUCCEEDED", before_version="sha256:after", after_version="sha256:before",
        executed_at=_now(), request_id="rb-1",
    )
    updated = service.record_rollback(record.proposal_ref, actor_id="alice", receipt=receipt)
    assert updated.record.rollback_status.value == "SUCCEEDED"
    again = service.record_rollback(record.proposal_ref, actor_id="alice", receipt=receipt)
    assert again.created is False


def test_rollback_retest_and_gain_evaluation_path() -> None:
    record = _applied_record(status=ProposalStatus.CONFIRMED)
    store = _FakeStore(record)
    submitted: list[VerificationRequest] = []

    def authorize_verification(_actor, _submission) -> bool:
        return True

    def authorize_judgment(actor, submission) -> bool:
        return actor != submission.proposal.proposer

    submitted_ids: list[str] = []

    def submit(request: VerificationRequest) -> str:
        submitted.append(request)
        submitted_ids.append(request.binding.request_id)
        return "TASK-RB-1"

    service = ProposalVerificationService(
        store, authorize_verification=authorize_verification,
        authorize_judgment=authorize_judgment, submit_retest=submit,
    )
    rollback_event = _event(
        record, "ROLLBACK", "alice", record.status.value,
        {"rollback_status": "SUCCEEDED", "request_id": "rb-1",
         "receipt": {"receipt_ref": "config-rb-1", "after_version": "sha256:before"}},
        when=_now(), prior=record.status.value,
    )
    store.record = replace(record, later_events=(*record.later_events, rollback_event))
    result = service.request_rollback_retest(
        store.record.proposal_ref, actor_id="alice",
        rollback_ref=rollback_event.event_ref, window=timedelta(hours=1),
    )
    assert result.binding.request_id in submitted_ids
    assert result.system_version == "sha256:before"
    assert result.task_id == "TASK-RB-1"

    # 自动收益判定：两周期均提升 0.05 以上 -> CONFIRMED
    verifying = _applied_record(status=ProposalStatus.VERIFYING)
    store2 = _FakeStore(verifying)
    service2 = ProposalVerificationService(
        store2, authorize_verification=authorize_verification,
        authorize_judgment=authorize_judgment,
    )
    # 给验证计划补上收益策略（fixture 里没有 gain_policy）
    record2 = verifying
    plan_event = next(e for e in record2.later_events if (e.detail or {}).get("phase") == "PLAN")
    payload = dict(plan_event.detail)
    plan = dict(payload["plan"])
    plan["gain_policy"] = VerificationGainPolicy(
        thresholds=(GainThreshold(metric_id="recall_cross_domain", direction="increase", min_delta=0.05),),
    ).model_dump(mode="json")
    payload["plan"] = plan
    new_plan_event = replace(plan_event, detail=payload)
    record2 = replace(record2, later_events=tuple(
        new_plan_event if e is plan_event else e for e in record2.later_events
    ))
    store2.record = record2
    verdict = service2.evaluate_gain(record2.proposal_ref, actor_id="bob")
    assert verdict.event.resulting_status == ProposalStatus.CONFIRMED.value
    assert verdict.event.detail["decision_kind"] == "AUTO_GAIN"
    assert verdict.event.detail["rollback_required"] is False


def test_json_config_executor_apply_and_rollback(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"top_k": 5, "model": "a"}), encoding="utf-8")
    executor = JsonConfigExecutor(
        path=config_path, target_id="SYS-1", component="retrieval",
        proposal_type=ProposalType.RETRIEVAL_CONFIG,
        allowed_keys=frozenset({"top_k"}), is_mock=True,
    )
    before_version = executor.current_version()
    source = _submission()
    request = __import__(
        "openkb_eval.evolve.proposal_lifecycle", fromlist=["ImplementationRequest"]
    ).ImplementationRequest(
        proposal_ref="proposal:test", request_id="req-1", executor_id="exec-1",
        target_id="SYS-1", target_component="retrieval", is_mock=True,
    )
    executor.apply(request, source)
    assert json.loads(config_path.read_text(encoding="utf-8"))["top_k"] == 8
    after_version = executor.current_version()
    assert after_version != before_version
    implementation = executor.lookup_implementation(request)
    assert implementation is not None and implementation.status == "APPLIED"

    rollback_request = RollbackRequest(
        proposal_ref="proposal:test", request_id="rb-1",
        implementation_event_ref="proposal-event:impl",
        authorization_ref="auth-1", executor_id="exec-1",
        target_id="SYS-1", target_component="retrieval", is_mock=True,
        before_version=after_version, restore_version=before_version,
    )
    receipt = executor.execute_rollback(rollback_request)
    assert receipt.status == "SUCCEEDED" and receipt.after_version == before_version
    assert json.loads(config_path.read_text(encoding="utf-8"))["top_k"] == 5
    assert executor.lookup_rollback(rollback_request) == receipt


class _FakeTransport:
    timeout_s = 10.0
    direct_loopback = False

    def __init__(self, rows: dict[str, dict[str, Any]], tasks: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.tasks = tasks
        self.created: list[tuple[dict[str, Any], str]] = []

    def create(self, body: dict[str, Any], key: str) -> str:
        self.created.append((body, key))
        return "TASK-RETEST-1"

    def detail(self, task_id: str) -> dict[str, Any]:
        return self.tasks[task_id]

    def result(self, code: str, query: dict[str, str]) -> dict[str, Any]:
        return self.rows[task_id_key(query)]


def task_id_key(query: dict[str, str]) -> str:
    return query["task_id"]


def _result_row(*, task_id: str, batch_id: str, value: float, version: str) -> dict[str, Any]:
    return {
        "metric_id": "recall_cross_domain",
        "metric_run_id": f"recall_cross_domain:QA-D2",
        "task_id": task_id,
        "batch_id": batch_id,
        "diagnostic_id": None,
        "adapter_id": "ADP-1",
        "tested_system": "SYS-1",
        "track": "PRIVATE",
        "status": "observation",
        "reason": "ok",
        "value": value,
        "unit": "ratio",
        "sample": {"valid_count": 10, "total_count": 10, "excluded_count": 0, "scanned_count": 10},
        "confidence_interval": {"level": 0.95, "lower": 0.1, "upper": 0.9, "method": "bootstrap"},
        "qualification": {"reportable": True, "reason": None},
        "coverage": {"selected_count": 1, "successful_probe_count": 1, "counted_count": 1, "complete": True},
        "record_kind": "formal",
        "provenance": {"registry_version": "reg-1", "scoring_version": "score-1",
                       "trigger_level": "T2", "system_version": version},
        "diagnostics": {},
        "datasets": [{"dataset_id": "QA-D2", "version": "v1",
                      "sampling_strategy": "first:count=1:seed=13", "selected_count": 1}],
        "evidence_refs": ["ref-1"],
        "scoring_evidence_refs": ["ref-2"],
    }


def test_http_verification_metric_submit_and_lookup() -> None:
    rows = {
        "SRC-T": _result_row(task_id="SRC-T", batch_id="SRC-B", value=0.6, version="sha256:before"),
        "TASK-RETEST-1": _result_row(
            task_id="TASK-RETEST-1", batch_id="B-RETEST", value=0.7, version="sha256:after",
        ),
    }
    tasks = {
        "TASK-RETEST-1": {
            "task": {
                "id": "TASK-RETEST-1", "tested_system": "SYS-1", "adapter_id": "ADP-1",
                "dataset_ids": ["QA-D2"], "trigger_level": "T2", "status": "completed",
                "finished_at": _now().isoformat(),
            },
            "metrics": [{
                "metric_id": "recall_cross_domain",
                "metric_run_id": "recall_cross_domain:QA-D2",
                "dataset_ids": ["QA-D2"],
            }],
        },
        "SRC-T": {
            "task": {
                "id": "SRC-T", "tested_system": "SYS-1", "adapter_id": "ADP-1",
                "dataset_ids": ["QA-D2"], "trigger_level": "T2", "status": "completed",
                "finished_at": _now().isoformat(),
            },
            "metrics": [{
                "metric_id": "recall_cross_domain",
                "metric_run_id": "recall_cross_domain:QA-D2",
                "dataset_ids": ["QA-D2"],
            }],
        },
    }
    transport = _FakeTransport(rows, tasks)
    metric = HttpVerificationMetric(
        transport, scope=_scope(), metric_ids=["recall_cross_domain"],
        level=TriggerLevel.T2,
        baseline_version=lambda _t, _b: "v1",
        current_version=lambda: "sha256:after",
    )
    baseline = metric.read_baseline("SRC-T", "SRC-B")
    assert baseline is not None and baseline.batch_id == "SRC-B"
    now = _now()
    request = VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:test", cycle_id="rb", request_id="retest:rb"),
        cycle=VerificationCycle(cycle_id="rb", starts_at=now - timedelta(minutes=1),
                                ends_at=now + timedelta(hours=1)),
        requested_at=now - timedelta(minutes=2),
        scope=_scope(), system_version="sha256:after",
        source_task_id="SRC-T", source_batch_id="SRC-B",
        metric_versions={"recall_cross_domain": "reg:score"},
        is_mock=False,
    )
    assert metric.submit_retest(request) == "TASK-RETEST-1"
    batch = metric.lookup_retest(request.model_copy(update={"task_id": "TASK-RETEST-1"}))
    assert batch is not None and batch.batch_id == "B-RETEST"
    assert batch.metrics[0].value == 0.7 and batch.metrics[0].dataset_id == "QA-D2"
