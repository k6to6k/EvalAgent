"""复测专用传输的任务、版本与来源约束。所有 HTTP 调用均由内存响应处理。"""

import json
from datetime import timedelta

import httpx
import pytest

from openkb_eval.agent_core.models import DatasetRef, MetricResultStatus, TriggerLevel
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError
from openkb_eval.evolve.tools.metric_http import VerificationTransport
from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric
from openkb_eval.evolve.verification_metric import (
    RetestBinding, VerificationCycle, VerificationRequest, VerificationScope,
)

from .evolve.test_metric_http import ManagementApi

CODE = "recall_cross_domain"
SCOPE = VerificationScope(
    target_id="qa-system", adapter_id="qa-adapter", track="PRIVATE",
    datasets=(DatasetRef(dataset_id="QA-D2", dataset_version="fixture-v1"),),
    sampling_ref="first:count=1:seed=13",
)


def _request() -> VerificationRequest:
    now = utcnow()
    return VerificationRequest(
        binding=RetestBinding(proposal_ref="proposal:x", cycle_id="one", request_id="retest:01"),
        cycle=VerificationCycle(cycle_id="one", starts_at=now, ends_at=now + timedelta(days=1)),
        requested_at=now, scope=SCOPE, system_version="after", source_task_id="first",
        source_batch_id="before", metric_versions={CODE: "registry:policy"}, is_mock=True,
    )


class Service(ManagementApi):
    def __init__(self) -> None:
        super().__init__(metric_id=CODE, dataset_id="QA-D2")
        self.task_level = "T2"
        self.result["provenance"].update(trigger_level="T2", registry_version="registry", scoring_version="policy")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        reply = super().__call__(request)
        if request.url.path.endswith("task-one/detail"):
            data = reply.json()
            data["task"]["finished_at"] = utcnow().isoformat()
            return httpx.Response(200, json=data)
        return reply


def _provider(client: httpx.Client, *, offline: bool = True, version: str = "after") -> HttpVerificationMetric:
    return HttpVerificationMetric(
        VerificationTransport(client), scope=SCOPE, metric_ids=[CODE], level=TriggerLevel.T2,
        baseline_version=lambda task, batch: "before", current_version=lambda: version, offline_replay=offline,
    )


def test_known_task_and_unknown_submission_keep_idempotency_key() -> None:
    service = Service()
    req = _request()
    with httpx.Client(base_url="http://127.0.0.1/api/v1/", trust_env=False,
                      transport=httpx.MockTransport(service)) as client:
        metric = _provider(client)
        service.responses["create"] = [httpx.ReadTimeout("response lost")]
        with pytest.raises(TimeoutError):
            metric.submit_retest(req)
        batch = metric.lookup_retest(req)
        assert batch and batch.retest == req.binding and batch.metrics[0].value == 0.0
        assert batch.metrics[0].metric_version == "registry:policy"
        calls = [r for phase, r in service.calls if phase == "create"]
        assert len(calls) == 2 and calls[0].content == calls[1].content
        assert all(r.headers["Idempotency-Key"] == "retest:01" for r in calls)
        assert json.loads(calls[0].content)["dataset_versions"] == {"QA-D2": "fixture-v1"}
        known = req.model_copy(update={"task_id": batch.task_id})
        service.task_status = "running"
        assert metric.lookup_retest(known) is None
        service.task_status = "completed"
        service.result["diagnostic_id"] = "another-request"
        with pytest.raises(ProposalLifecycleError):
            metric.lookup_retest(known)
        assert sum(phase == "create" for phase, _ in service.calls) == 2


@pytest.mark.parametrize("diagnostic", [None, "run-012-r1"])
def test_reportable_diagnostic_never_becomes_a_real_baseline(diagnostic):
    service = Service()
    service.result.update(diagnostic_id=diagnostic, record_kind="formal",
                          qualification={"reportable": True, "reason": None})
    with httpx.Client(base_url="https://metric.example/api/v1/", trust_env=False,
                      transport=httpx.MockTransport(service)) as client:
        baseline = _provider(client, offline=False).read_baseline("task-one", "batch-one")
        expected = MetricResultStatus.UNCERTAIN if diagnostic else MetricResultStatus.MEASURABLE
        assert baseline.metrics[0].status is expected


def test_non_loopback_must_reject_unqualified_baseline() -> None:
    service = Service()
    with httpx.Client(base_url="https://metric.example/api/v1/", trust_env=False,
                      transport=httpx.MockTransport(service)) as client:
        with pytest.raises(ValueError):
            _provider(client)
        metric = _provider(client, offline=False)
        baseline = metric.read_baseline("task-one", "batch-one")
        assert baseline and baseline.metrics[0].status is MetricResultStatus.UNCERTAIN
        with pytest.raises(ProposalLifecycleError):
            metric.read_baseline("task-one", "other-batch")
        with pytest.raises(ProposalLifecycleError):
            metric.submit_retest(_request())


@pytest.mark.parametrize("drift", ["scope", "version", "sampling", "dataset", "metric", "target"])
def test_scoped_retest_rejects_mismatches_before_judgment(drift: str) -> None:
    service = Service()
    req = _request()
    with httpx.Client(base_url="http://127.0.0.1/api/v1/", trust_env=False,
                      transport=httpx.MockTransport(service)) as client:
        metric = _provider(client, version="different" if drift == "version" else "after")
        if drift == "scope":
            req = req.model_copy(update={"scope": SCOPE.model_copy(update={"track": "PUBLIC"})})
        if drift == "sampling":
            service.result["datasets"][0]["sampling_strategy"] = "all"
        if drift == "dataset":
            service.result["datasets"][0]["version"] = "latest"
        if drift == "metric":
            service.metric_run_id = "another"
        if drift == "target":
            service.result["tested_system"] = "another"
        with pytest.raises(ProposalLifecycleError):
            metric.lookup_retest(req)
        if drift in {"scope", "version"}:
            assert not service.calls
