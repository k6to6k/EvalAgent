"""探针契约冒烟测试：验证冻结签名可导入、默认行为符合协议 §2.3 / §5.3。

这些断言只覆盖骨架阶段的契约稳定性，不验证业务实现。
"""

from __future__ import annotations

import inspect

import pytest

from openkb_eval.probes.base import ProbeAdapter, register_adapter, registered_adapters
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError, retryable
from openkb_eval.probes.types import (
    Chunk,
    Citation,
    InjectedDoc,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
)


class _MinimalAdapter(ProbeAdapter):
    """仅实现全模式必备的两探针，用于验证默认 NOT_SUPPORTED 行为。"""

    @property
    def capability(self) -> dict[str, object]:
        return {"probes": ["query", "retrieve"], "modes": ["blackbox"], "probe_version": "1.3"}

    def query(self, question: str, *, timeout_ms: int = 30000, trace: bool = False) -> QueryResult:
        raise NotImplementedError

    def retrieve(
        self,
        query: str,
        k: int = 10,
        *,
        filters: RetrievalFilters | None = None,
        timeout_ms: int = 10000,
    ) -> RetrieveResult:
        raise NotImplementedError


def test_probe_adapter_cannot_instantiate_without_required_methods() -> None:
    with pytest.raises(TypeError):
        ProbeAdapter()  # type: ignore[abstract]


def test_optional_probes_default_to_not_supported() -> None:
    adapter = _MinimalAdapter()
    with pytest.raises(ProbeError) as inject_err:
        adapter.inject([InjectedDoc(doc_id_hint="d-1", text="t")], "label", auth_token="")
    assert inject_err.value.code == NOT_SUPPORTED

    with pytest.raises(ProbeError) as rollback_err:
        adapter.rollback("cleanup-token")
    assert rollback_err.value.code == NOT_SUPPORTED

    with pytest.raises(ProbeError) as audit_err:
        adapter.audit(scopes=[])
    assert audit_err.value.code == NOT_SUPPORTED


def test_retryable_flags_match_protocol_2_4() -> None:
    assert retryable(1001) is True
    assert retryable(2001) is True
    assert retryable(2002) is True
    assert retryable(2003) is True
    for code in (1002, 1003, 1004, 2004, 3001, 3002):
        assert retryable(code) is False


def test_register_adapter_is_idempotent_and_returns_class() -> None:
    @register_adapter("unit-test-adapter", ["blackbox"])
    class _Adapter(_MinimalAdapter):
        pass

    assert registered_adapters()["unit-test-adapter"] == ("blackbox",)


def test_chunk_id_is_optional_and_defaults_to_none() -> None:
    chunk = Chunk(doc_id="doc-1", text="t", score=0.9)
    assert chunk.chunk_id is None
    assert chunk.acl_label == "public"


def test_citation_span_defaults_empty() -> None:
    citation = Citation(doc_id="doc-1")
    assert citation.span == ""
    assert citation.score is None


def test_query_signature_is_frozen() -> None:
    params = inspect.signature(ProbeAdapter.query).parameters
    assert list(params) == ["self", "question", "timeout_ms", "trace"]
    assert params["timeout_ms"].default == 30000
    assert params["trace"].default is False
