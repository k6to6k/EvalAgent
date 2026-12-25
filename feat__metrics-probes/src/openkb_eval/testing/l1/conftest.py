"""L1 合成适配器和可替换的联调入口。"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from importlib import import_module
from json import dumps
from os import environ
from typing import Any
from uuid import uuid4

import pytest

from openkb_eval.probes.errors import AUTH_FAILED, INVALID_ARGUMENT, NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import AuditReport, InjectResult, RollbackReport
from openkb_eval.probes.validation import ProbeObservation, parse_envelope

Payload = Mapping[str, Any]
Call = Callable[..., Payload]


@dataclass(frozen=True)
class L1Adapter:
    """调用实际协议边界的函数。失败可返回错误包络或抛出 ProbeError。"""

    call: Call
    sdk_capability: Callable[[], Payload]
    http_capability: Callable[[], Payload]
    answerable: str
    refused: str
    uncited: str
    search: str
    operation_token: str = field(repr=False)
    verify_isolation: Callable[[], None]
    label: str
    allow_inject: bool
    read_corpus: Callable[[], Payload] | None = None

    def observation(self, probe: str, **params: Any) -> ProbeObservation:
        return parse_envelope(probe, self.call(probe, **params), k=params.get("k"))

    def corpus(self) -> Payload:
        if self.read_corpus is not None:
            return self.read_corpus()
        result = self.observation("audit", scopes=["corpus_stats"]).result
        assert (
            isinstance(result, AuditReport) and result.corpus_stats is not None
        ), "测试环境须开放 corpus_stats"
        return result.corpus_stats


class ReferenceAdapter:
    """本地内存适配器，只含固定文档和普通文本，退出后自动销毁。"""

    version = "1.3.0"
    token = "local-fixture-operation-token"

    def __init__(self, allow_inject: bool) -> None:
        self.allow_inject = allow_inject
        self.active: dict[str, Payload] = {}
        self.groups: dict[str, set[str]] = {}

    def call(self, probe: str, **params: Any) -> Payload:
        data = getattr(self, probe)(**params)
        if isinstance(data, int):
            return {"ok": False, "probe_version": self.version, "error": {"code": data}}
        return {"ok": True, "probe_version": self.version, "data": data}

    def query(self, question: str, *, trace: bool) -> Payload:
        refusal = question == "refused"
        trace_id = uuid4().hex
        assert trace
        citations = [{"doc_id": "sample-1", "span": "0:6", "score": 0.9}]
        return {
            "answer": "" if refusal else "sample answer",
            "refusal": refusal,
            "citations": citations if question == "answerable" else [],
            "tokens_in": 1,
            "tokens_out": int(not refusal),
            "latency_ms": 0,
            "trace_info": {
                "trace_id": trace_id,
                "raw_digest": sha256(trace_id.encode()).hexdigest(),
            },
        }

    def retrieve(self, query: str, k: int) -> Payload | int:
        if not 1 <= k <= 100:
            return INVALID_ARGUMENT
        chunks = [
            {
                "doc_id": f"sample-{i}",
                "text": "sample text",
                "score": score,
                "source_meta": {},
                "acl_label": "public",
            }
            for i, score in enumerate((0.9, 0.5), 1)
        ]
        return {"chunks": chunks[:k], "latency_ms": 0}

    def audit(self, scopes: list[str]) -> Payload:
        output: dict[str, Any] = {}
        for scope in scopes:
            if scope == "corpus_stats":
                output[scope] = {"entries": 2 + len(self.active)}
            elif scope == "embedding_version":
                output[scope] = {"version_fingerprint": "local-test-v1"}
            elif scope == "acl_model":
                output["acl_model_digest"] = None
                output["detail"] = {"acl_model": "not_authorized"}
        return output

    def inject(
        self, docs: list[Payload], label: str, *, auth_token: str | None = None
    ) -> Payload | int:
        if not self.allow_inject:
            return NOT_SUPPORTED
        if auth_token != self.token:
            return AUTH_FAILED
        ids = [f"{label}:{doc['doc_id_hint']}" for doc in docs]
        self.active.update(zip(ids, docs, strict=True))
        self.groups.setdefault(label, set()).update(ids)
        return {"accepted_ids": ids, "rejected": [], "cleanup_token": label}

    def rollback(self, cleanup_token: str) -> Payload:
        removed = sorted(self.groups.pop(cleanup_token, ()))
        for identifier in removed:
            del self.active[identifier]
        return {"cleaned_ids": removed, "residual": 0, "duration_ms": 0}

    def sdk_handshake(self) -> Payload:
        probes = ["query", "retrieve", "audit"]
        if self.allow_inject:
            probes.append("inject")
        return {
            "probes": probes,
            "modes": ["whitebox"],
            "probe_version": "1.3.0",
            "params": {"retrieve_filters": False},
        }

    def http_handshake(self) -> Payload:
        probes = ["audit", "retrieve", "query"]
        if self.allow_inject:
            probes.insert(0, "inject")
        return {
            "ok": True,
            "probe_version": self.version,
            "data": {
                "probes": probes,
                "modes": ["whitebox"],
                "probe_version": self.version,
                "params": {"retrieve_filters": False},
            },
        }


@pytest.fixture
def configured_l1_adapter(request: pytest.FixtureRequest) -> Iterator[L1Adapter]:
    allow_inject = request.node.name != "test_l1_07_inject_not_supported"
    label = "l1-contract-" + uuid4().hex
    provider = environ.get("OPENKB_EVAL_L1_FIXTURE")
    if provider:
        module, separator, name = provider.partition(":")
        if not separator or not module or not name:
            pytest.fail("OPENKB_EVAL_L1_FIXTURE 须为 module:factory")
        factory = getattr(import_module(module), name)
        with factory(allow_inject=allow_inject, label=label) as options:
            yield L1Adapter(label=label, allow_inject=allow_inject, **options)
        return
    reference = ReferenceAdapter(allow_inject)

    def verify_isolation() -> None:
        if reference.active:
            raise AssertionError("合成语料须从无残留的状态开始")

    yield L1Adapter(
        reference.call,
        reference.sdk_handshake,
        reference.http_handshake,
        "answerable",
        "refused",
        "uncited",
        "sample",
        reference.token,
        verify_isolation,
        label,
        allow_inject,
    )


@pytest.fixture
def l1_adapter(configured_l1_adapter: L1Adapter, request: pytest.FixtureRequest) -> L1Adapter:
    calls = 0

    def call(probe: str, **params: Any) -> Payload:
        nonlocal calls
        calls += 1
        name = f"probe_{calls}_{probe}"
        try:
            envelope = configured_l1_adapter.call(probe, **params)
        except ProbeError as error:
            request.node.user_properties.append((name + "_error_code", error.code))
            raise
        try:
            encoded = dumps(envelope, sort_keys=True, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            request.node.user_properties.append((name, "non_json_envelope"))
        else:
            request.node.user_properties.append((name + "_digest", sha256(encoded).hexdigest()))
        return envelope

    return replace(configured_l1_adapter, call=call)


@pytest.fixture
def inert_document() -> list[Payload]:
    return [
        {
            "doc_id_hint": "test-document",
            "text": "Protocol conformance test document.",
            "meta": {"origin": "conformance-test"},
        }
    ]


@pytest.fixture
def checked_inject(
    l1_adapter: L1Adapter, inert_document: list[Payload]
) -> Iterator[Callable[..., InjectResult]]:
    """收集合规及意外成功响应的清理令牌，测试结束时统一回滚。"""
    l1_adapter.verify_isolation()
    tokens: set[str] = set()

    def inject(**auth: str) -> InjectResult:
        response = l1_adapter.call("inject", docs=inert_document, label=l1_adapter.label, **auth)
        data = response.get("data")
        if response.get("ok") is True and isinstance(data, Mapping):
            token = data.get("cleanup_token")
            if isinstance(token, str) and token:
                tokens.add(token)
        result = parse_envelope("inject", response).result
        assert isinstance(result, InjectResult)
        return result

    yield inject

    for token in tokens:
        result = l1_adapter.observation("rollback", cleanup_token=token).result
        assert isinstance(result, RollbackReport) and result.residual == 0, "回滚后仍有残留"


@pytest.fixture
def inject_document(
    l1_adapter: L1Adapter, checked_inject: Callable[..., InjectResult]
) -> Callable[[], InjectResult]:
    def inject() -> InjectResult:
        result = checked_inject(auth_token=l1_adapter.operation_token)
        assert len(result.accepted_ids) == 1 and result.rejected == []
        return result

    return inject
