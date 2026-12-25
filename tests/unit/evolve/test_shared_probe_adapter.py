from __future__ import annotations

from typing import Any

import pytest

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed
from openkb_eval.evolve.tools.probe_adapter import SharedAdapterReadOnlyProbeTransport
from openkb_eval.probes.capability import CapabilityManifest
from openkb_eval.probes.types import (
    AuditReport,
    Chunk,
    Citation,
    QueryResult,
    RetrieveResult,
)


class _FakeLayer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def query(self, question: str, **kwargs: Any) -> QueryResult:
        self.calls.append(("query", {"question": question, **kwargs}))
        return QueryResult(
            answer="缓存答案",
            citations=[Citation(doc_id="doc-1", span="0-2", score=0.9)],
            latency_ms=12,
            tokens_in=3,
            tokens_out=4,
            refusal=False,
            kb="fastgpt",
            probe_version="1.0.0",
        )

    def retrieve(self, query: str, **kwargs: Any) -> RetrieveResult:
        self.calls.append(("retrieve", {"query": query, **kwargs}))
        return RetrieveResult(
            chunks=[Chunk(
                doc_id="doc-1", chunk_id="c-1", text="HTTP 缓存内容", score=0.9,
                source_metadata={"title": "缓存"}, acl_label="public", rank=1,
            )],
            total_hint=1, latency_ms=7, scored=True, score_source="reported",
            probe_version="1.0.0",
        )

    def audit(self, scopes: list[str], **kwargs: Any) -> AuditReport:
        self.calls.append(("audit", {"scopes": scopes, **kwargs}))
        return AuditReport(
            blocks={
                "corpus_stats": {"n_docs": 1, "n_chunks": 2},
                "embedding_version": {"current_fingerprint": "fp"},
            },
            latency_ms=5, page_size=100, probe_version="1.0.0",
        )


class _FakeAdapter:
    name = "fg_whitebox"
    mode = "whitebox"
    base_url = "http://127.0.0.1:8091"

    def __init__(self, probes: list[str], *, modes: list[str] | None = None) -> None:
        self._probes = probes
        self._modes = modes or ["whitebox"]
        self.layer = _FakeLayer()
        self.closed = False

    @property
    def probe_layer(self) -> _FakeLayer:
        return self.layer

    def capability(self, refresh: bool = False) -> CapabilityManifest:
        return CapabilityManifest(
            probes=list(self._probes), modes=list(self._modes), probe_version="1.0.0",
        )

    def close(self) -> None:
        self.closed = True


def _transport(probes: list[str], *, modes: list[str] | None = None) -> tuple[
    SharedAdapterReadOnlyProbeTransport, _FakeAdapter,
]:
    adapter = _FakeAdapter(probes, modes=modes)
    return SharedAdapterReadOnlyProbeTransport(adapter, kb="fastgpt"), adapter


def test_whitebox_adapter_exposes_only_read_only_probes() -> None:
    transport, adapter = _transport(["query", "retrieve", "audit", "inject", "rollback"])
    try:
        assert transport.supported_probes() == {
            "capability", "query", "retrieve", "audit",
        }
        query_tool = transport.bind_tool(
            "probe.query", evidence_writer=lambda _: "file:///x",
        )
        assert query_tool.spec.name == "probe.query"
    finally:
        transport.close()
    assert adapter.closed


def test_blackbox_adapter_does_not_expose_audit() -> None:
    transport, _adapter = _transport(["query", "retrieve"], modes=["blackbox"])
    try:
        assert transport.supported_probes() == {"capability", "query", "retrieve"}
        with pytest.raises(ConfigError, match="未声明此能力"):
            transport.bind_tool("probe.audit", evidence_writer=lambda _: "file:///x")
    finally:
        transport.close()


def test_bridge_preserves_probe_fields_and_acl_context_mapping() -> None:
    transport, adapter = _transport(["query", "retrieve", "audit"])
    try:
        retrieve = transport.call(
            "probe.retrieve",
            {"query": "缓存", "k": 2, "filters": {"acl_context": "public"}},
            timeout_ms=1000,
        )
        assert retrieve.ok
        chunk = retrieve.data()["chunks"][0]
        assert chunk["doc_id"] == "doc-1"
        assert chunk["source_metadata"] == {"title": "缓存"}
        assert chunk["acl_label"] == "public"
        assert adapter.layer.calls[-1][1]["role"] == "public"

        query = transport.call("probe.query", {"question": "缓存是什么"}, timeout_ms=1000)
        assert query.ok
        assert query.data()["citations"][0]["doc_id"] == "doc-1"

        audit = transport.call(
            "probe.audit", {"scopes": ["corpus_stats", "embedding_version"]},
            timeout_ms=1000,
        )
        assert audit.ok
        assert audit.data()["corpus_stats"]["n_docs"] == 1
        assert audit.safe_summary()["missing_scopes"] == []
    finally:
        transport.close()


def test_bridge_maps_adapter_failure_to_agent_tool_failure() -> None:
    transport, adapter = _transport(["query"])
    try:
        def _raise(**_: Any) -> Any:
            raise AssertionError

        adapter.layer.query = _raise  # type: ignore[method-assign]
        with pytest.raises(ToolCallFailed) as exc:
            transport.call("probe.query", {"question": "缓存"}, timeout_ms=1000)
        assert exc.value.error_code == "2003"
        assert exc.value.detail["error_origin"] == "SHARED_ADAPTER"
    finally:
        transport.close()
