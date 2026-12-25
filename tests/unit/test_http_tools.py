from __future__ import annotations

import httpx
import pytest

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.catalog import StaticCatalog
from openkb_eval.evolve.tools.dataset_catalog import DatasetCatalogTool
from openkb_eval.evolve.tools.dataset_catalog_http import HttpxDatasetCatalogTransport
from openkb_eval.evolve.tools.http_tools import build_http_tools
from openkb_eval.evolve.tools.metric_http import HttpDiagnosticMetricRunTool
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import build_probe_request, parse_probe_response
from openkb_eval.evolve.tools.provider_contracts import to_agent_metric_registry


def _probe_response(data):
    return {"ok": True, "probe_version": "1.0.0", "data": data}


_UNSCORED = {
    "latency_ms": 1,
    "scored": False,
    "score_source": "unavailable",
    "chunks": [
        {"doc_id": "b", "text": "first", "score": None},
        {"doc_id": "a", "text": "second"},
    ],
}


def _parse_retrieve(data):
    request = build_probe_request("probe.retrieve", {"query": "contract", "k": 2})
    return parse_probe_response(request, 200, _probe_response(data), is_mock=False)


def test_unscored_retrieval_preserves_rank_and_score_presence():
    observation = _parse_retrieve(_UNSCORED)

    assert observation.data() == _UNSCORED
    assert observation.safe_summary()["scored"] is False
    assert observation.safe_summary()["score_source"] == "unavailable"
    assert observation.was_present("$.data.chunks[0].score")
    assert not observation.was_present("$.data.chunks[1].score")


@pytest.mark.parametrize(("update", "field"), [
    ({"scored": True}, "$.data.score_source"),
    ({"score_source": "reported"}, "$.data.score_source"),
    ({"chunks": [{"doc_id": "b", "text": "x", "score": "unknown"}]}, "$.data.chunks[].score"),
    ({"scored": True, "score_source": "reported"}, "$.data.chunks[].score"),
    ({"scored": True, "score_source": "reported", "chunks": [
        {"doc_id": "b", "text": "first", "score": 0.2},
        {"doc_id": "a", "text": "second", "score": 0.8},
    ]}, "$.data.chunks"),
])
def test_retrieve_keeps_strict_checks_for_missing_conflicting_or_unordered_scores(update, field):
    with pytest.raises(ToolCallFailed) as error:
        _parse_retrieve({**_UNSCORED, **update})

    assert error.value.error_code == "PROBE_RESPONSE_INVALID"
    assert error.value.detail["field"] == field


def test_metric_registry_conversion_keeps_provider_version_and_levels():
    entries = [
        {"code": "recall", "trigger_levels": ("T0", "T2"), "evaluator_llm": False},
        {"code": "judged", "trigger_levels": ("T3",), "evaluator_llm": True},
    ]
    assert to_agent_metric_registry("metric-registry-version", entries) == {
        "version": "metric-registry-version",
        "metrics": [
            {"metric_id": "recall", "trigger_levels": ["T0", "T2"],
             "backend_type": "deterministic"},
            {"metric_id": "judged", "trigger_levels": ["T3"], "backend_type": "llm_judge"},
        ],
    }
    with pytest.raises(ValueError):
        to_agent_metric_registry("metric-registry-version", [entries[0], entries[0]])
    with pytest.raises(ValueError):
        to_agent_metric_registry(
            "metric-registry-version", [dict(entries[1], trigger_levels=("T0",))],
        )


@pytest.mark.parametrize("echo", [{}, {"default_kb": "different"}])
def test_bhtbk_target_requires_capability_to_confirm_kb(echo):
    def reply(request):
        assert request.headers["X-OpenKB-KB"] == "target"
        return httpx.Response(200, json=_probe_response({
            "probes": ["retrieve"], "modes": ["whitebox"], "probe_version": "1.0.0", **echo,
        }))

    with HttpxReadOnlyProbeTransport(
        "https://probe.example", "token", kb="target", is_mock=False,
        transport=httpx.MockTransport(reply),
    ) as probe, pytest.raises(ToolCallFailed) as error:
        probe.supported_probes()

    assert error.value.error_code == "PROBE_TARGET_MISMATCH"
    assert error.value.detail["retryable"] is False


def test_http_tools_preflights_bound_probe_and_exact_dataset_metadata():
    response_kb = "target"

    def probe_reply(request):
        assert request.headers["X-OpenKB-KB"] == "target"
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_probe_response({
                "probes": ["retrieve", "audit", "inject", "rollback"],
                "modes": ["whitebox"], "default_kb": "target",
                "probe_version_manifest": {"probe_version": "1.0.0", "major": 1},
                "params": {"retrieve_filters": False, "acl": "none"},
                "audit_scopes_detail": {
                    "corpus_stats": {"implemented": True, "authorized": True},
                    "embedding_version": {
                        "implemented": True, "authorized": True, "blocks": ["collections"],
                    },
                    "acl_model": {
                        "implemented": True, "authorized": False, "blocks": ["digest"],
                    },
                },
                "stale_sensitive_rule": {"enabled": False},
            }))
        assert request.url.path == "/probe/v1/retrieve"
        return httpx.Response(200, json=_probe_response(dict(_UNSCORED, kb=response_kb)))

    def dataset_reply(request):
        assert request.url.path == "/api/v1/datasets/catalog"
        assert request.url.params["track"] == "PRIVATE"
        assert request.headers["X-Role"] == "agent"
        return httpx.Response(200, json={
            "code": 0, "request_id": "catalog-request", "data": {"items": [{
                "dataset_id": "contract-test", "version": "resource-v1", "name": "metadata",
                "group": "retrieval_qa", "track": "PRIVATE", "version_locked": True,
                "case_schema_ref": "schema:test", "case_schema_provisioned": False,
                "case_schema_fields": [], "case_count": 0,
                "sampling_constraints": {
                    "max_sample_size": 1, "strategies": ["all"], "require_role": "operator",
                },
                "access_boundary": {
                    "gold_visible_to": ["operator"], "raw_sample_channel": "execution-chain-only",
                },
            }]},
        })

    def unexpected_metric_request(_request):
        pytest.fail("工具装配不应创建 Metric 任务")

    captured = []

    def write_evidence(observation):
        captured.append(observation.raw_envelope())
        return "memory://contract/retrieve"

    with (
        HttpxReadOnlyProbeTransport(
            "https://probe.example", "token", kb="target", is_mock=False,
            transport=httpx.MockTransport(probe_reply),
        ) as probe,
        HttpxDatasetCatalogTransport(
            "https://dataset.example", transport=httpx.MockTransport(dataset_reply),
        ) as dataset_transport,
        httpx.Client(transport=httpx.MockTransport(unexpected_metric_request)) as client,
    ):
        dataset = DatasetCatalogTool(dataset_transport, timeout_ms=1000)
        metric = HttpDiagnosticMetricRunTool(
            client, adapter_id="adapter", tested_system="system", track="PRIVATE",
            level=TriggerLevel.T2, metric_catalog=StaticCatalog(), sampling={"strategy": "all"},
            is_mock=False,
        )
        registry, snapshot = build_http_tools(
            probe, dataset, metric, evidence_writer=write_evidence,
        )
        assert {spec.name for spec in registry.list_specs()} == {
            "dataset.list", "metric.run", "probe.capability", "probe.retrieve", "probe.audit",
        }
        assert registry.get("metric.run") is metric
        assert snapshot.find("contract-test").dataset_version == "resource-v1"
        assert probe.metric_capability() == {
            "probe_version": "1.0.0", "probes": ["retrieve", "audit"], "modes": ["whitebox"],
            "params": {"retrieve_filters": False, "acl": "none"},
            "audit_scopes_detail": {"embedding_version": ["collections"]},
        }

        retrieve = registry.get("probe.retrieve")
        output = retrieve.invoke({"query": "contract", "k": 2})
        assert output.is_mock is False and output.payload["scored"] is False
        assert captured[0]["data"]["chunks"] == _UNSCORED["chunks"]

        response_kb = "another-target"
        with pytest.raises(ToolCallFailed) as mismatch:
            retrieve.invoke({"query": "contract", "k": 2})
        assert mismatch.value.error_code == "PROBE_TARGET_MISMATCH"
        assert len(captured) == 1

        with pytest.raises(ConfigError) as error:
            build_http_tools(
                probe, DatasetCatalogTool(dataset_transport, timeout_ms=1000, is_mock=True),
                metric, evidence_writer=write_evidence,
            )
        assert error.value.error_code == "REAL_TOOLS_REQUIRED"


def test_non_catalog_404_retains_http_status_without_a_snapshot():
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(404, json={"detail": "missing"}),
    )
    with HttpxDatasetCatalogTransport("https://dataset.example", transport=transport) as http:
        tool = DatasetCatalogTool(http, timeout_ms=1000)
        with pytest.raises(ToolCallFailed) as error:
            tool.invoke({})

    assert error.value.error_code == "DATASET_RESPONSE_INVALID"
    assert error.value.detail["http_status"] == 404
