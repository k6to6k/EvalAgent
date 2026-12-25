from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed
from openkb_eval.agent_core.models import EvalRecipe, RecipeStep, StepStatus, TriggerLevel
from openkb_eval.evolve.catalog import ProbeCatalog
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.stages.action import ActionExecutionPolicy, ActionStage
from openkb_eval.evolve.tools.handoff_metric import (
    AsyncMockMetricRunTool,
    MetricServiceError,
    MetricTaskPolicy,
    MetricTaskState,
    MetricTaskStatus,
    MockMetricTaskService,
)
from openkb_eval.evolve.tools.mock_tools import build_mock_registry
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import build_probe_request, parse_probe_response


_FIXTURES = {"recall": {"metric_id": "recall", "status": "MEASURABLE", "score": 0.8}}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def advance(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def _context(round_number: int = 1) -> RunContext:
    return RunContext("RUN-1", "SYS-MOCK", TriggerLevel.T2, "mock", utcnow(), BudgetLedger(),
                      round=round_number)


def _step(tool="metric.run", params=None) -> RecipeStep:
    return RecipeStep(
        step_id=1, tool=tool, params={"metric_id": "recall"} if params is None else params,
        purpose="测试", expected_evidence="证据", stop_condition="取得结果",
    )


def _metric(service, clock, policy=None):
    return AsyncMockMetricRunTool(
        service, policy=policy, monotonic=lambda: clock.now, sleep=clock.advance,
    )


def test_create_poll_result_and_retry_after_lost_create_ack():
    class LostAckService(MockMetricTaskService):
        def create(self, *args, **kwargs):
            task_id = super().create(*args, **kwargs)
            keys.append(task_id)
            if len(keys) == 1:
                raise TimeoutError
            return task_id

    keys = []
    service = LostAckService(_FIXTURES)
    clock = Clock()
    ctx = _context()
    step = _step()
    tool = _metric(service, clock)
    output = tool.invoke_for_step(ctx, step, step.params)

    assert output.payload["diagnostic_id"] == "RUN-1-r1"
    assert output.payload["task_id"] == keys[0] == keys[1]
    assert output.payload["batch_id"].startswith("MOCK-BATCH-")
    assert len({output.payload[name] for name in ("diagnostic_id", "task_id", "batch_id")}) == 3
    assert output.payload["score"] == 0.8
    assert output.payload["request_retry_count"] == ctx.budget.tool_retries == 1
    assert [call["operation"] for call in service.calls] == ["create", "create", "poll", "poll", "result"]
    first, second = service.calls[:2]
    assert first["idempotency_key"] == second["idempotency_key"]
    assert first["timeout_s"] == 900
    assert first["judge_timeout_s"] == 60
    assert clock.waits == [2, 2, 4]
    next_round = tool.invoke_for_step(_context(2), step, step.params)
    assert next_round.payload["diagnostic_id"] == "RUN-1-r2"
    assert next_round.payload["task_id"] != output.payload["task_id"]
    assert next_round.payload["batch_id"] != output.payload["batch_id"]


def test_mock_service_same_key_concurrently_and_conflicting_replay():
    service = MockMetricTaskService(_FIXTURES)
    request = {"metric_id": "recall", "diagnostic_id": "RUN-1-r1"}
    headers = {"Idempotency-Key": "repeat"}
    kwargs = {"headers": headers, "timeout_s": 30, "judge_timeout_s": 60}
    with ThreadPoolExecutor(max_workers=4) as executor:
        tasks = list(executor.map(lambda _: service.create(request, **kwargs), range(10)))
    assert len(set(tasks)) == 1
    with pytest.raises(MetricServiceError) as error:
        service.create({**request, "dataset_version": "v2"}, **kwargs)
    assert error.value.http_status == 409


@pytest.mark.parametrize(("http_status", "attempts"), [(400, 1), (503, 4)])
def test_metric_retry_classified_by_http_status(http_status, attempts):
    class Service(MockMetricTaskService):
        def create(self, request, *, headers, **kwargs):
            keys.append(headers["Idempotency-Key"])
            raise MetricServiceError(http_status)

    keys = []
    step = _step()
    ctx = _context()
    with pytest.raises(ToolCallFailed) as error:
        _metric(Service(_FIXTURES), Clock()).invoke_for_step(ctx, step, step.params)
    assert len(keys) == attempts and len(set(keys)) == 1
    assert error.value.detail["http_status"] == http_status
    assert error.value.detail["request_retry_count"] == ctx.budget.tool_retries == attempts - 1


@pytest.mark.parametrize("from_result", [False, True])
def test_na_stops_without_retry(from_result):
    fixtures = {"recall": {"status": "N_A", "reason": "缺指标能力"}} if from_result else {}
    service = MockMetricTaskService(fixtures, pending_polls=0)
    ctx = _context()
    step = _step()
    output = _metric(service, Clock()).invoke_for_step(ctx, step, step.params)
    assert output.payload["status"] == "N_A"
    assert output.payload["reason"]
    operations = ["create", "poll", "result"] if from_result else ["create", "poll"]
    assert [call["operation"] for call in service.calls] == operations
    assert ctx.budget.tool_retries == 0


def test_deadline_caps_polling_and_remaining_timeout():
    service = MockMetricTaskService(_FIXTURES, pending_polls=100)
    clock = Clock()
    step = _step()
    policy = MetricTaskPolicy(total_timeout_s=27, judge_timeout_s=31)
    with pytest.raises(ToolCallFailed) as error:
        _metric(service, clock, policy).invoke_for_step(_context(), step, step.params)
    assert error.value.error_code == "METRIC_TIMEOUT"
    assert clock.waits == [2, 4, 8, 10, 3]
    assert [call["timeout_s"] for call in service.calls] == [27, 25, 21, 13, 3]
    assert service.calls[0]["judge_timeout_s"] == 31
    assert service.calls[-1]["operation"] == "poll"


@pytest.mark.parametrize(
    ("state", "batch_from_task", "expected_code"),
    [
        (MetricTaskState.FAILED, False, "METRIC_TASK_FAILED"),
        (MetricTaskState.COMPLETED, True, "METRIC_PROTOCOL_INVALID"),
        (MetricTaskState.COMPLETED, False, "METRIC_PROTOCOL_INVALID"),
    ],
)
def test_failed_task_or_invalid_batch_never_fetches_result(state, batch_from_task, expected_code):
    class Service(MockMetricTaskService):
        def poll(self, task_id, *, timeout_s):
            self.calls.append({"operation": "poll"})
            return MetricTaskStatus(task_id, state, task_id if batch_from_task else None)

    service = Service(_FIXTURES)
    step = _step()
    with pytest.raises(ToolCallFailed) as error:
        _metric(service, Clock()).invoke_for_step(_context(), step, step.params)
    assert error.value.error_code == expected_code
    assert [call["operation"] for call in service.calls] == ["create", "poll"]


def _envelope(data):
    return {"ok": True, "probe_version": "1.3.0", "data": data}


def _capability(probes, **fields):
    return httpx.Response(200, json=_envelope({
        "probes": probes, "modes": ["greybox"], "probe_version": "1.3.0",
        **fields,
    }))


def _error(status, code=1001):
    return httpx.Response(status, json={
        "ok": False, "probe_version": "1.3.0",
        "error": {"code": code, "message": "raw", "retryable": True, "detail": {"trace_id": "TR-1"}},
    })


def _probe(handler, **kwargs):
    return HttpxReadOnlyProbeTransport(
        "https://probe.mock", "mock-token", is_mock=True, transport=httpx.MockTransport(handler),
        **kwargs,
    )


@pytest.mark.parametrize("manifest", [
    "1.3",
    {
        "probe_version": "1.3.0", "major": 1,
        "probes": dict.fromkeys(("query", "audit", "inject"), "1.3.0"),
    },
], ids=["legacy", "structured"])
def test_capability_catalog_and_http_whitelist_share_snapshot(manifest):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/capability"):
            return _capability(["query", "audit", "inject"], probe_version_manifest=manifest)
        if request.url.path.endswith("/audit"):
            return httpx.Response(200, json=_envelope({"latency_ms": 3, "changelog": [], "acl_model_digest": None}))
        raise AssertionError("目录外能力不应进入 HTTP")

    with _probe(handler) as probe:
        assert isinstance(probe, ProbeCatalog)
        assert probe.supported_probes() == {"query", "audit", "capability"}
        assert probe.probe_version() == "1.3.0"
        audit = probe.bind_tool("probe.audit")
        registry, _ = build_mock_registry({}, probe_tools=[audit])
        assert registry.get("probe.audit") is audit
        assert not registry.has("probe.retrieve")
        output = audit.invoke({"scopes": ["changelog", "acl_model"]})
        assert output.payload["missing_scopes"] == ["acl_model"]
        assert output.payload["latency_ms"] == 3
        assert output.payload["request_started"]
        capability = probe.bind_tool("probe.capability").invoke({})
        assert capability.payload["request_started"] is False
        assert capability.payload["probes"] == ["audit", "capability", "query"]
        with pytest.raises(ConfigError) as error:
            probe.bind_tool("probe.retrieve")
        assert error.value.error_code == "PROBE_CAPABILITY_UNAVAILABLE"
    assert [request.url.path for request in requests] == ["/probe/v1/capability", "/probe/v1/audit"]
    assert json.loads(requests[1].content) == {"scopes": ["changelog", "acl_model"]}


_PROBE_RESPONSE_CASES = {
    "capability": ({}, {"probes": ["query"], "modes": ["whitebox"], "probe_version": "1.3.0"}),
    "query": (
        {"question": "Mock", "trace": True},
        {"answer": "回复", "citations": [], "latency_ms": 3, "tokens_in": 2, "tokens_out": 2},
    ),
    "retrieve": ({"query": "Mock"}, {"latency_ms": 3}),
    "audit": ({"scopes": ["acl_model", "embedding_version"]}, {"latency_ms": 3}),
}


def _parse_probe(tool, **fields):
    params, data = _PROBE_RESPONSE_CASES[tool]
    return parse_probe_response(
        build_probe_request(f"probe.{tool}", params),
        200, _envelope({**data, **fields}), is_mock=False,
    )


@pytest.mark.parametrize(("trace_field", "trace"), [
    ("trace_info", {"trace_id": "TR-1", "raw_digest": ""}),
    ("trace", {"trace_id": "TR-1", "response_sha256": "a" * 64, "context": [{"text": "私有证据"}]}),
])
def test_query_trace_reaches_summary_and_preserves_original_response(trace_field, trace):
    observation = _parse_probe("query", **{trace_field: trace})

    assert observation.safe_summary()["trace_id"] == "TR-1"
    assert "私有证据" not in repr(observation.safe_summary())
    assert observation.data() == {**_PROBE_RESPONSE_CASES["query"][1], trace_field: trace}


def test_retrieve_metadata_alias_does_not_mask_missing_acl():
    chunks = [
        {"doc_id": "a", "text": "甲", "score": 1, "source_meta": {}, "acl_label": "public"},
        {"doc_id": "b", "text": "乙", "score": 0.5, "source_metadata": {"title": "乙"}},
        {"doc_id": "c", "text": "丙", "score": 0},
    ]
    observation = _parse_probe("retrieve", chunks=chunks)

    assert observation.data()["chunks"] == chunks
    assert observation.safe_summary()["missing_required_chunk_fields"] == [
        {"index": 1, "fields": ["acl_label"]},
        {"index": 2, "fields": ["source_meta", "acl_label"]},
    ]
    assert observation.safe_summary()["acl_labels_present"] is False


@pytest.mark.parametrize(("capability_fields", "labels", "retrieve_version", "acl_note"), [
    pytest.param({"params": {"acl": "none"}}, ["public"], "1.3.0",
                 "服务端声明无 ACL", id="no-acl"),
    pytest.param({"fields": {"acl_label": False}}, ["public"], "1.3.0",
                 "服务端声明不提供标签", id="no-label-capability"),
    pytest.param({"params": {"acl": "label"}}, ["public", None], "1.3.0",
                 "回包有片段缺少有效标签", id="missing-label"),
    pytest.param({"params": {"acl": "label"}}, ["public", "   "], "1.3.0",
                 "回包有片段缺少有效标签", id="blank-label"),
    pytest.param({"params": {"acl": "label"}}, ["public", "public"], "1.3.0",
                 "ACL 标签已返回，来源待核验", id="ambiguous-public"),
    pytest.param({}, [], "1.3.0", "ACL 无可核验片段", id="no-chunks"),
    pytest.param({"default_kb": "other", "params": {"acl": "none"}}, ["public"], "1.3.0",
                 "握手与检索指向不同知识库", id="mismatched-scope"),
    pytest.param({"params": {"acl": "label"}}, ["public"], "1.3.1",
                 "握手与检索的探针版本不一致", id="mismatched-version"),
])
def test_retrieve_acl_note_reaches_action_evidence(
    capability_fields, labels, retrieve_version, acl_note,
):
    chunks = []
    for index, label in enumerate(labels):
        chunk = {"doc_id": f"doc-{index}", "text": "证据原文", "score": 1, "source_meta": {}}
        if label is not None:
            chunk["acl_label"] = label
        chunks.append(chunk)
    envelope = _envelope({"kb": "target", "latency_ms": 3, "chunks": chunks})
    envelope["probe_version"] = retrieve_version
    requested_paths = []
    archived = []

    def handler(request):
        requested_paths.append(request.url.path)
        if request.url.path == "/probe/v1/capability":
            return _capability(["retrieve"], **capability_fields)
        assert request.url.path == "/probe/v1/retrieve"
        return httpx.Response(200, json=envelope)

    def record_evidence(observation):
        archived.append(observation)
        return "local-evidence://probe/retrieve"

    with HttpxReadOnlyProbeTransport(
        "https://probe.mock", "mock-token", is_mock=False, transport=httpx.MockTransport(handler),
    ) as probe:
        tool = probe.bind_tool("probe.retrieve", evidence_writer=record_evidence)
        registry, _ = build_mock_registry({}, probe_tools=[tool])
        ctx = _context()
        ctx.recipe = EvalRecipe(
            recipe_id="R", incident_ref="I", intent="检索证据",
            steps=[_step("probe.retrieve", {"query": "Mock"})],
        )
        outcome = ActionStage(registry).run(ctx)

    assert outcome.status == "ACTION_OK"
    evidence, = ctx.action_report.evidence
    assert acl_note in evidence.summary
    assert "证据原文" not in evidence.summary
    assert requested_paths == ["/probe/v1/capability", "/probe/v1/retrieve"]
    observation, = archived
    assert observation.raw_envelope() == envelope
    present = all(label is not None for label in labels) if labels else None
    assert observation.safe_summary()["acl_labels_present"] is present


@pytest.mark.parametrize("acl_fields", [
    {"acl_model": "acl-fingerprint"},
    {"acl_model_digest": {"digest": "acl-fingerprint", "policy_summary": "旧版摘要"}},
    {"acl_model": "acl-fingerprint", "acl_model_digest": {"digest": "acl-fingerprint"}},
])
def test_audit_acl_shapes_preserve_raw_response_and_partial_degradation(acl_fields):
    observation = _parse_probe("audit", **acl_fields, embedding_version=None)

    assert observation.safe_summary()["missing_scopes"] == ["embedding_version"]
    assert observation.data() == {"latency_ms": 3, **acl_fields, "embedding_version": None}


@pytest.mark.parametrize(("tool", "fields", "error_path"), [
    ("capability", {"probe_version_manifest": {"probe_version": "1.4.0"}}, "$.data.probe_version"),
    ("query", {"trace_info": {"trace_id": "TR-1"}, "trace": {"trace_id": "TR-2"}}, "$.data.trace"),
    ("query", {"trace": {"trace_id": "TR-1", "response_sha256": "invalid"}},
     "$.data.trace.response_sha256"),
    ("retrieve", {"chunks": [{"doc_id": "a", "text": "甲", "score": 1,
                               "source_meta": {}, "source_metadata": {"title": "甲"}}]},
     "$.data.chunks[].source_metadata"),
    ("audit", {"acl_model": "a", "acl_model_digest": {"digest": "b"}}, "$.data.acl_model_digest"),
    ("audit", {"acl_model_digest": "a"}, "$.data.acl_model_digest"),
])
def test_probe_rejects_conflicting_or_malformed_compatibility_fields(tool, fields, error_path):
    with pytest.raises(ToolCallFailed) as error:
        _parse_probe(tool, **fields)

    assert error.value.error_code == "PROBE_RESPONSE_INVALID"
    assert error.value.detail["field"] == error_path
    assert error.value.detail["retryable"] is False


@pytest.mark.parametrize(("manifest", "error_path"), [
    ({"probe_version": "1.3.0", "major": 2}, "$.data.probe_version_manifest.major"),
    ({"probe_version": "1.3.0", "probes": {"query": "2.0.0"}},
     "$.data.probe_version_manifest.probes"),
])
def test_probe_structured_manifest_rejects_incompatible_major(manifest, error_path):
    with pytest.raises(ToolCallFailed) as error:
        _parse_probe("capability", probe_version_manifest=manifest)

    assert error.value.error_code == "1003"
    assert error.value.detail["field"] == error_path


@pytest.mark.parametrize(("tool", "timeout_ms"), [("query", 30_000), ("retrieve", 10_000)])
def test_http_stage_and_wire_timeouts_match_defaults_and_overrides(tool, timeout_ms):
    captured = []

    def handler(request):
        if request.url.path.endswith("/capability"):
            return _capability([tool])
        captured.append(request)
        data = {"latency_ms": 0}
        if tool == "query":
            data.update(answer="mock", citations=[], tokens_in=1, tokens_out=1)
        else:
            data["chunks"] = []
        return httpx.Response(200, json=_envelope(data))

    short_key = "question" if tool == "query" else "query"
    for milliseconds, options in [(timeout_ms, {}), (1234, {f"{tool}_timeout_ms": 1234})]:
        with _probe(handler, **options) as probe:
            entry = probe.bind_tool(f"probe.{tool}")
            assert entry.spec.timeout_ms == milliseconds
            entry.invoke({short_key: "Mock"})
            assert captured[-1].extensions["timeout"]["read"] == milliseconds / 1000
            assert json.loads(captured[-1].content)["timeout_ms"] == milliseconds


@pytest.mark.parametrize(
    ("response", "expected_attempts", "expected_code"),
    [
        (lambda: _error(400), 1, "1001"),
        (lambda: _error(503), 4, "2003"),
        (lambda: httpx.Response(503, content=b"unavailable"), 4, "2003"),
        (lambda: httpx.Response(503, json={"not": "an envelope"}), 4, "2003"),
        (lambda: _error(503, 1004), 1, "1004"),
        (lambda: _error(200, 2001), 1, "2001"),
    ],
)
def test_action_retry_only_for_transient_http(response, expected_attempts, expected_code):
    paths = []

    def handler(request):
        if request.url.path.endswith("/capability"):
            return _capability(["retrieve"])
        paths.append(request.url.path)
        return response()

    with _probe(handler) as probe:
        probe.supported_probes()
        registry, _ = build_mock_registry({}, probe_tools=[probe.bind_tool("probe.retrieve")])
        policy = ActionExecutionPolicy(max_attempts=4, retry_delay_ms=1, max_retry_delay_ms=1)
        ctx = _context()
        step = _step("probe.retrieve", {"query": "Mock"})
        ctx.recipe = EvalRecipe(recipe_id="R", incident_ref="I", intent="Mock", steps=[step])
        ActionStage(registry, policy=policy).run(ctx)

    assert paths == ["/probe/v1/retrieve"] * expected_attempts
    result = ctx.action_report.steps[0]
    assert result.error_code == expected_code
    assert result.retry_count == expected_attempts - 1
    assert result.status in (StepStatus.FAILED, StepStatus.NOT_SUPPORTED)


@pytest.mark.parametrize(("network_error", "code"), [(httpx.ReadTimeout, "1001"), (httpx.ConnectError, "2003")])
def test_http_transport_failure_has_retryability_and_attempt_identifier(network_error, code):
    def handler(request):
        if request.url.path.endswith("/capability"):
            return _capability(["retrieve"])
        raise network_error("not exposed")

    with _probe(handler) as probe:
        tool = probe.bind_tool("probe.retrieve")
        with pytest.raises(ToolCallFailed) as error:
            tool.invoke({"query": "Mock"})
    assert error.value.error_code == code
    assert error.value.detail["retryable"] is True
    assert error.value.detail["call_id"]
    assert "not exposed" not in error.value.message
