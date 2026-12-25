"""Fourth-handoff metric requests through the real Action and SQLite handoff."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import httpx
import pytest

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.models import EvalRecipe, RecipeStep, StepStatus, TriggerLevel
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.catalog import static_catalog
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, _mock_catalog_snapshot, load_scenario
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.stages.action import ActionStage, StepObservation
from openkb_eval.evolve.tools.handoff_metric import MetricTaskPolicy
from openkb_eval.evolve.tools.metric_http import HttpDiagnosticMetricRunTool, read_metric_result

_DATASET = {"dataset_id": "QA-D1", "dataset_version": "fixture-v1"}
_ADAPTER = "qa-adapter"
_TARGET = "qa-system"
_METRIC = "recall_in_domain"
_TASK = "task-one"
_BATCH = "batch-one"
_RESULT_REF = (
    f"metrics/{_METRIC}/detail?tested_system={_TARGET}&task_id={_TASK}"
    f"&adapter_id={_ADAPTER}&dataset_id=QA-D1#batch_id={_BATCH}&dataset_version=fixture-v1"
)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class ManagementApi:
    def __init__(self, *, metric_id: str = _METRIC, dataset_id: str = "QA-D1") -> None:
        self.metric_id = metric_id
        self.dataset_id = dataset_id
        self.calls: list[tuple[str, httpx.Request]] = []
        self.responses: dict[str, list[httpx.Response | httpx.TransportError]] = {}
        self.accepted = {
            "task_id": _TASK,
            "status": "queued",
            "progress": 0,
            "report_ids": [],
            "report_status": "not_generated",
        }
        self.task_status = "completed"
        self.task_level = "T0"
        self.task_dataset_ids = [dataset_id]
        self.metric_run_id = f"{metric_id}:{dataset_id}"
        self.provider_metric_id = "same_domain_recall" if metric_id == _METRIC else metric_id
        self.result: dict[str, Any] = {
            "metric_id": self.provider_metric_id,
            "metric_run_id": self.metric_run_id,
            "task_id": _TASK,
            "batch_id": _BATCH,
            "diagnostic_id": "RUN-METRIC-r1",
            "adapter_id": _ADAPTER,
            "tested_system": _TARGET,
            "track": "PRIVATE",
            "status": "observation",
            "reason": "合成测试",
            "value": 0.0,
            "unit": "ratio",
            "sample": {
                "valid_count": 1,
                "total_count": 1,
                "excluded_count": 0,
                "scanned_count": None,
            },
            "confidence_interval": {
                "level": 0.95,
                "lower": 0.0,
                "upper": 0.5,
                "method": "percentile_bootstrap_95",
            },
            "qualification": {"reportable": False, "reason": "合成测试"},
            "coverage": {
                "selected_count": 1,
                "successful_probe_count": 1,
                "counted_count": 1,
                "complete": True,
            },
            "record_kind": "diagnostic",
            "provenance": {"trigger_level": "T0"},
            "diagnostics": {"execution_error_count": 0},
            "datasets": [
                {
                    "dataset_id": dataset_id,
                    "version": "fixture-v1",
                    "selected_count": 1,
                    "sampling_strategy": "first:count=1:seed=13",
                }
            ],
            "evidence_refs": ["eval-ref"],
            "scoring_evidence_refs": ["scoring-ref"],
        }
        self.broken_result = False
        self.after_create: Callable[[], None] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        phases = {
            "/api/v1/tasks/create": "create",
            f"/api/v1/tasks/{_TASK}/detail": "poll",
            f"/api/v1/metrics/{self.metric_id}/detail": "result",
        }
        phase = phases[request.url.path]
        self.calls.append((phase, request))
        if self.responses.get(phase):
            response = self.responses[phase].pop(0)
            if isinstance(response, httpx.TransportError):
                raise response
            return response
        if phase == "create":
            assert request.method == "POST"
            self.result["diagnostic_id"] = json.loads(request.content)["diagnostic_id"]
            if self.after_create is not None:
                self.after_create()
            return httpx.Response(202, json=self.accepted)
        assert request.method == "GET"
        if phase == "poll":
            return httpx.Response(
                200,
                json={
                    "task": {
                        "id": _TASK,
                        "adapter_id": _ADAPTER,
                        "tested_system": _TARGET,
                        "dataset_ids": self.task_dataset_ids,
                        "status": self.task_status,
                        "trigger_level": self.task_level,
                    },
                    "metrics": [
                        {
                            "metric_id": self.provider_metric_id,
                            "metric_run_id": self.metric_run_id,
                            "dataset_ids": [self.dataset_id],
                        }
                    ],
                },
            )
        assert dict(request.url.params) == {
            "tested_system": _TARGET,
            "task_id": _TASK,
            "adapter_id": _ADAPTER,
            "dataset_id": self.dataset_id,
        }
        return httpx.Response(200, json={"result": [] if self.broken_result else self.result})

    def set_unavailable(self, task_status: str, metric_status: str) -> None:
        self.task_status = task_status
        self.result.update(
            status=metric_status, value=None, confidence_interval=None, reason="本轮无可用样本"
        )
        self.result["sample"]["valid_count"] = 0
        self.result["coverage"].update(complete=False, counted_count=0)


def _step(metric_id: str = "recall_in_domain", dataset_version: str | None = "fixture-v1") -> RecipeStep:
    params = {"metric_id": metric_id}
    if dataset_version is not None:
        params["dataset_version"] = dataset_version
    return RecipeStep(
        step_id=1,
        tool="metric.run",
        params=params,
        purpose="按版本重测",
        expected_evidence="核对合成计分结果",
        stop_condition="取得任务终态",
    )


def _catalog(count: int, dataset_ids: tuple[str, ...] = ("QA-D1",)) -> DatasetCatalogSnapshot:
    return DatasetCatalogSnapshot.model_validate(
        {
            "request_id": "fixture-catalog",
            "fetched_at": utcnow(),
            "items": [
                {
                    **_DATASET,
                    "dataset_id": dataset_id,
                    "name": "fixture",
                    "track": "PRIVATE",
                    "group": "retrieval_qa",
                    "version_locked": False,
                    "case_schema_ref": "fixture://qa-d1",
                    "case_schema_provisioned": False,
                    "case_schema_fields": [],
                    "sampling_constraints": {
                        "max_sample_size": 10,
                        "strategies": ["all", "first", "random"],
                        "require_role": "operator",
                    },
                    "access_boundary": {
                        "gold_visible_to": ["metric"],
                        "raw_sample_channel": "execution-chain-only",
                    },
                    "case_count": count,
                }
                for dataset_id in dataset_ids
            ],
        }
    )


@contextmanager
def _tool(
    api: ManagementApi,
    clock: Clock,
    *,
    sampling: dict[str, Any] | None = None,
    policy: MetricTaskPolicy | None = None,
    allowed_levels: tuple[str, ...] = ("T0",),
    is_mock: bool = True,
) -> Iterator[HttpDiagnosticMetricRunTool]:
    with httpx.Client(
        base_url="http://localhost/api/v1", transport=httpx.MockTransport(api)
    ) as http:
        yield HttpDiagnosticMetricRunTool(
            http,
            adapter_id=_ADAPTER,
            tested_system=_TARGET,
            track="PRIVATE",
            level=TriggerLevel.T0,
            metric_catalog=static_catalog(metrics={api.metric_id: allowed_levels}),
            sampling=sampling or {"strategy": "first", "count": 1, "seed": 13},
            is_mock=is_mock,
            monotonic=lambda: clock.now,
            sleep=clock.sleep,
            policy=policy,
        )


def _run(
    api: ManagementApi,
    *,
    clock: Clock | None = None,
    sampling: dict[str, Any] | None = None,
    sample_size: int | None = 1,
    catalog: DatasetCatalogSnapshot | None = None,
    use_catalog: bool = True,
    dataset_ids: tuple[str, ...] = ("QA-D1",),
    dataset_version: str | None = "fixture-v1",
    stratification: tuple[str, ...] = (),
    policy: MetricTaskPolicy | None = None,
    allowed_levels: tuple[str, ...] = ("T0",),
    is_mock: bool = True,
    tool_is_mock: bool | None = None,
) -> tuple[RunContext, StepObservation]:
    if use_catalog and catalog is None:
        catalog = _catalog(1, dataset_ids)
    metric_id = api.metric_id
    recipe = EvalRecipe.model_validate(
        {
            "recipe_id": "RECIPE-METRIC",
            "incident_ref": "INC-METRIC",
            "intent": "QA 回归",
            "steps": [_step(metric_id, dataset_version)],
            "dataset_refs": [{**_DATASET, "dataset_id": dataset_id} for dataset_id in dataset_ids],
            "sampling_intent": {"sample_size": sample_size, "stratification": list(stratification)},
        }
    )
    ctx = RunContext(
        "RUN-METRIC",
        _TARGET,
        TriggerLevel.T2,
        "fixture",
        utcnow(),
        BudgetLedger(),
        recipe=recipe,
        dataset_catalog_snapshot=catalog,
        is_mock=is_mock,
    )
    observations: list[StepObservation] = []
    with _tool(
        api, clock or Clock(), sampling=sampling, policy=policy, allowed_levels=allowed_levels,
        is_mock=is_mock if tool_is_mock is None else tool_is_mock,
    ) as tool:
        registry = ToolRegistry()
        registry.register(tool)
        ActionStage(registry, step_observer=lambda _, __, obs: observations.append(obs)).run(ctx)
    (observation,) = observations
    return ctx, observation


def test_live_action_uses_result_ref_as_non_mock_evidence():
    api = ManagementApi()
    ctx, step = _run(api, is_mock=False)

    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]
    assert step.result.status is StepStatus.OK and not step.result.is_mock
    assert step.output is not None and not step.output.is_mock
    assert step.output.payload["is_mock"] is False
    assert step.output.payload["record_kind"] == "diagnostic"
    assert step.output.payload["qualification"]["reportable"] is False
    (evidence,) = ctx.evidence
    assert not evidence.is_mock
    assert evidence.locator == step.output.payload["result_ref"] == _RESULT_REF
    with _tool(api, Clock(), is_mock=False) as tool:
        row = read_metric_result(tool.client, evidence.locator)
    assert (row["task_id"], row["batch_id"]) == (_TASK, _BATCH)


@pytest.mark.parametrize("strategy", ["first", "random", "all"])
def test_exact_sampling_levels_and_zero_score(strategy):
    api = ManagementApi()
    sampling = {"strategy": strategy, "count": 1, "seed": 13}
    actual = f"{strategy}:count=1:seed=13"
    if strategy == "all":
        sampling = {"strategy": strategy}
        actual = "all"
    api.result["datasets"][0]["sampling_strategy"] = actual
    ctx, step = _run(api, sampling=sampling)
    assert step.result.status is StepStatus.OK and step.output is not None
    payload = step.output.payload
    assert payload["score"] == payload["value"] == 0.0
    assert payload["provider_metric_id"] == "same_domain_recall" and payload["metric_id"] == _METRIC
    assert (
        payload["provider_task_status"] == "completed"
        and payload["provider_status"] == "observation"
    )
    assert payload["sample"]["scanned_count"] is None and payload["sample_count"] == 1
    assert payload["ci_lower"] == 0.0 and payload["ci_upper"] == 0.5
    assert payload["request_receipt"] == api.accepted and payload["batch_id"] == _BATCH
    assert len(ctx.evidence) == 1
    assert payload["result_ref"] == _RESULT_REF
    assert ctx.evidence[0].locator == "mock://metric.run/step-1" and ctx.evidence[0].is_mock
    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]
    assert (payload["diagnostic_id"], payload["task_id"], payload["batch_id"]) == (
        "RUN-METRIC-r1", _TASK, _BATCH,
    )
    request = api.calls[0][1]
    assert payload["idempotency_key"] == request.headers["Idempotency-Key"]
    assert json.loads(request.content) == payload["metric_request"] == {
        "adapter_id": _ADAPTER,
        "dataset_ids": ["QA-D1"],
        "dataset_versions": {"QA-D1": "fixture-v1"},
        "metric_ids": [_METRIC],
        "diagnostic_id": "RUN-METRIC-r1",
        "trigger_level": "T0",
        "report_format": "markdown",
        "sampling": sampling,
    }


def test_task_with_mismatched_dataset_is_rejected_before_result_read():
    api = ManagementApi()
    api.task_dataset_ids = ["QA-D2"]
    ctx, step = _run(api)
    assert step.result.error_code == "METRIC_PROTOCOL_INVALID" and not ctx.evidence
    assert step.error_detail["field"] == "$.task.dataset_ids"
    assert step.error_detail["task_id"] == _TASK and step.error_detail["batch_id"] is None
    assert [phase for phase, _ in api.calls] == ["create", "poll"]


@pytest.mark.parametrize("wrong_id", ["recall_in_domain:QA-D2", "same_domain_recall:QA-D1"])
def test_matching_summary_and_result_still_require_canonical_metric_run_id(wrong_id):
    api = ManagementApi()
    api.metric_run_id = api.result["metric_run_id"] = wrong_id
    ctx, step = _run(api)
    assert step.result.error_code == "METRIC_PROTOCOL_INVALID" and not ctx.evidence
    assert step.error_detail["field"] == "$.result.metric_run_id"
    assert step.error_detail["task_id"] == _TASK and step.error_detail["batch_id"] is None
    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]


@pytest.mark.parametrize("dataset_id", ["QA-D1", "QA-D2"])
def test_ndcg_uses_explicit_dataset_when_recipe_versions_are_shared(dataset_id):
    api = ManagementApi(metric_id="ndcg", dataset_id=dataset_id)
    selector = f"{dataset_id}@fixture-v1"
    ctx, step = _run(api, dataset_ids=("QA-D1", "QA-D2"), dataset_version=selector)
    assert step.result.status is StepStatus.OK and step.output is not None
    assert len(ctx.evidence) == 1
    assert step.output.payload["metric_run_id"] == f"ndcg:{dataset_id}"
    assert step.output.payload["dataset_version"] == selector
    assert json.loads(api.calls[0][1].content)["dataset_versions"] == {dataset_id: "fixture-v1"}


@pytest.mark.parametrize("dataset_version", [None, "fixture-v1"])
def test_ndcg_rejects_ambiguous_recipe_datasets_before_create(dataset_version):
    api = ManagementApi(metric_id="ndcg")
    ctx, step = _run(api, dataset_ids=("QA-D1", "QA-D2"), dataset_version=dataset_version)
    assert step.result.error_code == "METRIC_SCOPE_REQUIRED" and not ctx.evidence and not api.calls


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ("seed", "METRIC_SAMPLING_MISMATCH"),
        ("count", "METRIC_SAMPLING_MISMATCH"),
        ("strategy", "METRIC_SAMPLING_MISMATCH"),
        ("version", "METRIC_PROTOCOL_INVALID"),
        ("task_level", "METRIC_TRIGGER_MISMATCH"),
        ("provenance", "METRIC_TRIGGER_MISMATCH"),
    ],
)
def test_sample_and_trigger_drift_yield_no_evidence(mutation, code):
    api = ManagementApi()
    dataset = api.result["datasets"][0]
    if mutation == "seed":
        dataset["sampling_strategy"] = "first:count=1:seed=99"
    elif mutation == "count":
        dataset["selected_count"] = 2
    elif mutation == "strategy":
        dataset["sampling_strategy"] = "random:count=1:seed=13"
    elif mutation == "version":
        dataset["version"] = "stale-version"
    elif mutation == "task_level":
        api.task_level = "T2"
    else:
        api.result["provenance"]["trigger_level"] = "T2"
    ctx, step = _run(api)
    assert step.result.error_code == code and not ctx.evidence


@pytest.mark.parametrize(
    "change,code",
    [
        ({"sampling": {"strategy": "all"}, "use_catalog": False}, "METRIC_SAMPLING_UNSUPPORTED"),
        ({"use_catalog": False}, "METRIC_SCOPE_REQUIRED"),
        (
            {"sampling": {"strategy": "random", "count": 1}, "use_catalog": False},
            "METRIC_SCOPE_REQUIRED",
        ),
        ({"catalog": _catalog(1, ("QA-D2",))}, "METRIC_SCOPE_REQUIRED"),
        ({"stratification": ("domain",)}, "METRIC_SAMPLING_UNSUPPORTED"),
        ({"allowed_levels": ("T2",)}, "METRIC_TRIGGER_UNSUPPORTED"),
        ({"sampling": {"strategy": "first", "count": 1, "seed": "bad"}}, "METRIC_PROTOCOL_INVALID"),
        ({"is_mock": False, "tool_is_mock": True}, "METRIC_SCOPE_REQUIRED"),
        ({"is_mock": True, "tool_is_mock": False}, "METRIC_SCOPE_REQUIRED"),
    ],
)
def test_invalid_dispatch_is_rejected_locally(change, code):
    api = ManagementApi()
    ctx, step = _run(api, **change)
    assert step.result.error_code == code and api.calls == [] and not ctx.evidence


def test_all_uses_catalog_count():
    api = ManagementApi()
    api.result["datasets"][0]["sampling_strategy"] = "all"
    ctx, step = _run(api, sampling={"strategy": "all"}, sample_size=None, catalog=_catalog(2))
    assert step.result.error_code == "METRIC_SAMPLING_MISMATCH" and not ctx.evidence


@pytest.mark.parametrize(
    "mutation",
    [
        "value_out_of_range",
        "missing_value",
        "reverse_ci",
        "non_object",
        "coverage",
        "incomplete_receipt",
    ],
)
def test_schema_and_interval_errors_are_structured(mutation):
    api = ManagementApi()
    if mutation == "value_out_of_range":
        api.result["value"] = 1.25
    elif mutation == "missing_value":
        api.set_unavailable("no_results", "na")
        api.result.pop("value")
    elif mutation == "reverse_ci":
        api.result["confidence_interval"].update(lower=0.8, upper=0.2)
    elif mutation == "non_object":
        api.broken_result = True
    elif mutation == "coverage":
        api.result["coverage"].pop("complete")
    else:
        api.accepted.pop("report_status")
    ctx, step = _run(api)
    assert step.result.error_code == "METRIC_PROTOCOL_INVALID" and not ctx.evidence
    assert step.result.retry_count == 0 and step.error_detail is not None
    if mutation == "incomplete_receipt":
        assert step.error_detail["field"] == "$.report_status" and len(api.calls) == 1


def _http_error(status: int, code: str | None = None) -> httpx.Response:
    if code is None:
        return httpx.Response(status, content=b"upstream unavailable")
    return httpx.Response(
        status,
        json={
            "error": {
                "code": code,
                "message": "test error",
                "request_id": "req-error",
                "details": [],
            }
        },
    )


def test_503_reuses_request_and_counts_it_on_step_and_budget():
    api = ManagementApi()
    api.responses["create"] = [_http_error(503)]
    clock = Clock()
    ctx, step = _run(api, clock=clock)
    first, second = [request for phase, request in api.calls if phase == "create"]
    assert first.content == second.content
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert clock.waits == [2, 2]
    assert step.result.retry_count == ctx.budget.tool_retries == 1
    assert step.output.payload["request_retry_count"] == 1


def test_retries_are_cumulative_across_create_and_poll():
    api = ManagementApi()
    api.responses = {phase: [_http_error(503) for _ in range(2)] for phase in ("create", "poll")}
    ctx, step = _run(api)
    assert [phase for phase, _ in api.calls] == ["create", "create", "create", "poll", "poll"]
    assert step.result.error_code == "METRIC_HTTP_ERROR" and not ctx.evidence
    assert step.result.retry_count == ctx.budget.tool_retries == 3
    assert (
        step.error_detail["task_id"] == _TASK
        and step.error_detail["request_receipt"] == api.accepted
    )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("REQUEST_CONFLICT", "METRIC_HTTP_ERROR"),
        (None, "METRIC_PROTOCOL_INVALID"),
    ],
)
def test_409_is_single_attempt_and_requires_structured_error(error, code):
    api = ManagementApi()
    api.responses["create"] = [_http_error(409, error)]
    ctx, step = _run(api)
    assert step.result.error_code == code and step.result.retry_count == 0
    assert len(api.calls) == 1 and not ctx.evidence
    assert step.error_detail.get("provider_error_code") == error


def test_http_read_timeout_retries_the_same_create():
    api = ManagementApi()
    api.responses["create"] = [httpx.ReadTimeout("受理响应未读到")]
    ctx, step = _run(api)
    first, second = [request for phase, request in api.calls if phase == "create"]
    assert first.content == second.content
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert step.result.status is StepStatus.OK
    assert step.result.retry_count == ctx.budget.tool_retries == 1


@pytest.mark.parametrize("ack_crosses_deadline", [False, True])
def test_deadline_preserves_accepted_task_and_stops_before_poll(ack_crosses_deadline):
    api, clock = ManagementApi(), Clock()
    if ack_crosses_deadline:
        api.after_create = lambda: clock.sleep(2)
    ctx, step = _run(api, clock=clock, policy=MetricTaskPolicy(total_timeout_s=1))
    assert step.result.error_code == "METRIC_TIMEOUT" and step.error_detail["task_id"] == _TASK
    assert step.error_detail["request_receipt"] == api.accepted
    assert step.error_detail["metric_request"] == json.loads(api.calls[0][1].content)
    assert step.error_detail["idempotency_key"] == api.calls[0][1].headers["Idempotency-Key"]
    assert [phase for phase, _ in api.calls] == ["create"] and not ctx.evidence


def test_active_http_task_polls_with_exponential_backoff_capped_at_ten_seconds():
    api, clock = ManagementApi(), Clock()
    api.task_status = "running"
    ctx, step = _run(api, clock=clock, policy=MetricTaskPolicy(total_timeout_s=27))
    assert [phase for phase, _ in api.calls] == ["create", "poll", "poll", "poll", "poll"]
    assert clock.waits == [2, 4, 8, 10, 3]
    assert step.result.error_code == "METRIC_TIMEOUT" and step.error_detail["task_id"] == _TASK
    assert step.error_detail["provider_task_status"] == "running" and not ctx.evidence


@pytest.mark.parametrize("is_mock", [True, False])
@pytest.mark.parametrize("strategy", ["first", "all"])
def test_resume_accepted_task_uses_original_scope_without_another_create(strategy, is_mock):
    api = ManagementApi()
    sampling = {"strategy": "all"} if strategy == "all" else None
    if strategy == "all":
        api.result["datasets"][0]["sampling_strategy"] = "all"
    ctx, timed_out = _run(
        api, policy=MetricTaskPolicy(total_timeout_s=1), sampling=sampling, is_mock=is_mock,
    )
    assert timed_out.result.error_code == "METRIC_TIMEOUT"
    assert timed_out.result.is_mock is is_mock
    archived = json.loads(json.dumps(timed_out.error_detail))

    clock = Clock()
    with _tool(api, clock, sampling=sampling, allowed_levels=(), is_mock=is_mock) as tool:
        output = tool.resume_for_step(ctx, ctx.recipe.steps[0], archived)

    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]
    assert all(request.method == "GET" for _, request in api.calls[1:])
    assert clock.waits == []
    assert output.payload["task_id"] == _TASK
    assert output.payload["batch_id"] == _BATCH
    assert output.payload["result_ref"] == _RESULT_REF
    assert output.is_mock is is_mock
    assert output.evidence_locator == (None if is_mock else _RESULT_REF)
    assert output.payload["idempotency_key"] == archived["idempotency_key"]
    assert output.payload["request_receipt"] == archived["request_receipt"]


@pytest.mark.parametrize(("field", "replacement"), [
    ("diagnostic_id", "another-run-r1"),
    ("idempotency_key", "another-step"),
    ("metric_request", {}),
    ("task_id", "different-task"),
    ("is_mock", False),
])
def test_resume_rejects_unbound_receipt_before_http(field, replacement):
    api = ManagementApi()
    ctx, timed_out = _run(api, policy=MetricTaskPolicy(total_timeout_s=1))
    archived = {**timed_out.error_detail, field: replacement}

    with _tool(api, Clock()) as tool, pytest.raises(ToolCallFailed) as error:
        tool.resume_for_step(ctx, ctx.recipe.steps[0], archived)

    assert error.value.error_code == "METRIC_RESUME_INVALID"
    assert [phase for phase, _ in api.calls] == ["create"]


def test_resume_rechecks_known_batch():
    api = ManagementApi()
    ctx, timed_out = _run(api, policy=MetricTaskPolicy(total_timeout_s=1))
    archived = {**timed_out.error_detail, "batch_id": _BATCH}
    api.result["batch_id"] = "different-batch"

    with _tool(api, Clock()) as tool, pytest.raises(ToolCallFailed) as error:
        tool.resume_for_step(ctx, ctx.recipe.steps[0], archived)

    assert error.value.error_code == "METRIC_RESUME_BATCH_MISMATCH"
    assert error.value.detail["batch_id"] == _BATCH
    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]


def test_resume_keeps_retry_count_and_receipt_when_waiting_again():
    api = ManagementApi()
    api.responses["create"] = [_http_error(503)]
    policy = MetricTaskPolicy(total_timeout_s=3, max_retries=1)
    ctx, timed_out = _run(api, policy=policy)
    assert timed_out.error_detail["request_retry_count"] == 1

    api.task_status = "running"
    with _tool(api, Clock(), policy=policy) as tool, pytest.raises(ToolCallFailed) as error:
        tool.resume_for_step(ctx, ctx.recipe.steps[0], timed_out.error_detail)

    assert error.value.error_code == "METRIC_TIMEOUT"
    assert error.value.detail["request_retry_count"] == ctx.budget.tool_retries == 1
    assert error.value.detail["request_receipt"] == timed_out.error_detail["request_receipt"]
    assert [phase for phase, _ in api.calls] == ["create", "create", "poll", "poll"]


def test_resume_surfaces_provider_interruption():
    api = ManagementApi()
    ctx, timed_out = _run(api, policy=MetricTaskPolicy(total_timeout_s=1))
    api.responses["poll"] = [httpx.Response(200, json={
        "task": {
            "id": _TASK, "adapter_id": _ADAPTER, "tested_system": _TARGET,
            "dataset_ids": ["QA-D1"], "status": "failed", "trigger_level": "T0",
        },
        "error": {"code": "RUN_INTERRUPTED", "message": "服务在任务结束前中断"},
    })]
    api.responses["result"] = [_http_error(404, "NOT_FOUND")]

    with _tool(api, Clock()) as tool, pytest.raises(ToolCallFailed) as error:
        tool.resume_for_step(ctx, ctx.recipe.steps[0], timed_out.error_detail)

    assert error.value.error_code == "METRIC_TASK_FAILED"
    assert error.value.detail["provider_error_code"] == "RUN_INTERRUPTED"
    assert error.value.detail["task_id"] == _TASK
    assert [phase for phase, _ in api.calls] == ["create", "poll", "result"]


@pytest.mark.parametrize("is_mock", [True, False])
def test_formal_result_is_not_imported_by_diagnostic_adapter(is_mock):
    api = ManagementApi()
    api.result["record_kind"] = "formal"
    api.result["qualification"]["reportable"] = True
    ctx, step = _run(api, is_mock=is_mock)
    assert step.result.error_code == "METRIC_QUALIFICATION_MISMATCH" and not ctx.evidence
    assert step.result.is_mock is is_mock


@pytest.mark.parametrize("drift", ["batch_id", "task_id", "version", "metric_run_id"])
def test_archived_result_ref_rejects_mismatched_results(drift):
    api = ManagementApi()
    if drift == "version":
        api.result["datasets"][0]["version"] = "fixture-v2"
    else:
        api.result[drift] = "different-value"
    with _tool(api, Clock()) as tool, pytest.raises(ToolCallFailed) as err:
        read_metric_result(tool.client, _RESULT_REF)
    assert err.value.error_code == "METRIC_PROTOCOL_INVALID"
    assert [phase for phase, _ in api.calls] == ["result"]


@pytest.mark.parametrize("locator", [
    f"https://elsewhere.invalid/{_RESULT_REF}",
    _RESULT_REF.split("#")[0],
    _RESULT_REF.replace("dataset_version=fixture-v1", "dataset_version=latest"),
    _RESULT_REF.replace("dataset_id=QA-D1", "dataset_id=QA-D1&dataset_id=QA-D2"),
])
def test_result_ref_rejects_unscoped_requests_before_http(locator):
    api = ManagementApi()
    with _tool(api, Clock()) as tool, pytest.raises(ToolCallFailed) as err:
        read_metric_result(tool.client, locator)
    assert err.value.error_code == "METRIC_PROTOCOL_INVALID" and not api.calls


def test_result_ref_round_trips_through_handoff_archive(tmp_path):
    api = ManagementApi()
    scenario = load_scenario(DEFAULT_SCENARIO)
    scenario["target_id"] = _TARGET
    scenario["plan"]["steps"][1] = _step().model_copy(update={"step_id": 2}).model_dump()
    scenario["plan"].update(dataset_refs=[deepcopy(_DATASET)], sampling_intent={"sample_size": 1})
    with closing(sqlite3.connect(tmp_path / "handoff.sqlite3")) as db, _tool(api, Clock()) as tool:
        runtime = HandoffEvolutionRuntime(db, tmp_path / "payloads")
        runtime.run(scenario, run_id="RUN-METRIC", catalog_snapshot=_catalog(1), metric_tool=tool)
        task_id, batch_id, metric_run_id, detail, payload_ref = db.execute("""
            SELECT s.task_id,s.batch_id,o.metric_run_id,o.detail_json,e.payload_ref
            FROM handoff_step_result s JOIN handoff_metric_observation o ON o.step_result_id=s.id
            JOIN handoff_evidence e ON e.step_result_id=s.id WHERE s.tool='metric.run'
        """).fetchone()
        observation = json.loads(detail)
        evidence = json.loads(Path(payload_ref).read_text(encoding="utf-8"))
        result = read_metric_result(tool.client, observation["result_ref"])
        assert observation["result_ref"] == evidence["payload"]["result_ref"] == _RESULT_REF
        assert evidence["evidence"]["locator"] == "mock://metric.run/step-2"
        assert evidence["evidence"]["is_mock"] and result["record_kind"] == "diagnostic"
        assert result["qualification"]["reportable"] is False
        assert (result["task_id"], result["batch_id"], result["metric_run_id"]) == (
            task_id, batch_id, metric_run_id,
        )
        for field in ("evidence_refs", "scoring_evidence_refs"):
            assert observation[field] == evidence["payload"][field] == result[field]
        assert db.execute("SELECT COUNT(*) FROM attribution_record").fetchone() == (1,)


@pytest.mark.parametrize(
    ("wire_task", "wire_result", "step_status", "db_status"),
    [
        ("partial", "observation", "UNCERTAIN", "partial"),
        ("failed", "failed", "FAILED", "failed"),
        ("no_results", "na", "NOT_SUPPORTED", None),
    ],
)
def test_provider_task_state_persists_without_success_evidence(
    tmp_path, wire_task, wire_result, step_status, db_status
):
    api = ManagementApi()
    api.task_status = wire_task
    api.result["coverage"]["complete"] = False
    if wire_result in {"failed", "na"}:
        api.set_unavailable(wire_task, wire_result)
    scenario = load_scenario(DEFAULT_SCENARIO)
    scenario["target_id"] = _TARGET
    scenario["plan"].update(
        steps=[_step().model_dump()],
        dataset_refs=[deepcopy(_DATASET)],
        sampling_intent={"sample_size": 1},
    )
    with closing(sqlite3.connect(":memory:")) as db, _tool(api, Clock()) as tool:
        runtime = HandoffEvolutionRuntime(db, tmp_path / "payloads")
        run = runtime.run(
            scenario, run_id="RUN-METRIC", catalog_snapshot=_catalog(1), metric_tool=tool
        )
        assert not run.context.evidence
        received, batch_id, raw, detail, receipt, projected, level = db.execute("""
            SELECT s.result_json,s.batch_id,o.provider_task_status,o.detail_json,o.receipt_json,
                   r.status,r.level
            FROM handoff_step_result s JOIN handoff_metric_observation o ON o.step_result_id=s.id
            LEFT JOIN run r ON s.related_run_id=r.id WHERE s.tool='metric.run'
        """).fetchone()
        assert json.loads(received)["status"] == step_status
        assert (batch_id, raw, projected, level) == (
            _BATCH,
            wire_task,
            db_status,
            "T0" if db_status else None,
        )
        raw_result = json.loads(detail)
        assert raw_result["metric_request"] == json.loads(api.calls[0][1].content)
        assert "result_ref" not in raw_result
        assert raw_result["evidence_refs"] == api.result["evidence_refs"]
        assert raw_result["scoring_evidence_refs"] == api.result["scoring_evidence_refs"]
        assert (
            raw_result["provider_status"] == wire_result
            and raw_result["value"] == api.result["value"]
        )
        assert raw_result["coverage"]["complete"] is False
        assert raw_result["record_kind"] == "diagnostic" and json.loads(receipt) == api.accepted
        assert db.execute("SELECT COUNT(*) FROM evidence").fetchone() == (0,)


def test_extension_can_open_older_handoff_database(tmp_path):
    scenario = load_scenario(DEFAULT_SCENARIO)
    with closing(sqlite3.connect(":memory:")) as db:
        runtime = HandoffEvolutionRuntime(db, tmp_path / "payloads")
        runtime.run(scenario, run_id="RUN-BEFORE")
        # Reproduce an existing v1.2 database that predates the new Metric observation table.
        db.execute("DROP TABLE handoff_metric_observation")
        assert db.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone() == (3,)
        runtime.run(
            scenario,
            run_id="RUN-AFTER",
            catalog_snapshot=_mock_catalog_snapshot(scenario, run_id="RUN-AFTER"),
        )
        assert db.execute("SELECT COUNT(*) FROM handoff_step_result").fetchone() == (6,)
        assert db.execute("SELECT COUNT(*) FROM handoff_metric_observation").fetchone() == (1,)
