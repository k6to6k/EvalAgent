from __future__ import annotations

from fastapi.testclient import TestClient

from openkb_eval.probe_service import create_app
from openkb_eval.probes.types import (
    AuditReport,
    InjectResult,
    QueryResult,
    RetrieveResult,
    RollbackReport,
)


class _Manifest:
    probe_version = "1.0.0"
    scopes = ["corpus_stats"]

    def to_dict(self) -> dict:
        return {"probes": ["query", "retrieve", "audit", "inject", "rollback"],
                "modes": ["whitebox"], "probe_version": "1.0.0"}


class _FakeAdapter:
    inject_token = "inject-secret"

    def __init__(self) -> None:
        self.last: tuple[str, dict] | None = None

    def manifest(self) -> _Manifest:
        return _Manifest()

    def query(self, question: str, **kw) -> QueryResult:
        self.last = ("query", {"question": question, **kw})
        return QueryResult(answer="ok", citations=[])

    def retrieve(self, query: str, **kw) -> RetrieveResult:
        self.last = ("retrieve", {"query": query, **kw})
        return RetrieveResult(chunks=[])

    def audit(self, scopes: list[str], **kw) -> AuditReport:
        self.last = ("audit", {"scopes": scopes, **kw})
        return AuditReport(blocks={scope: None for scope in scopes})

    def inject(self, docs, label, *, auth_token=None, **kw) -> InjectResult:
        self.last = ("inject", {"docs": docs, "label": label, "auth_token": auth_token})
        return InjectResult(accepted_ids=["x"], cleanup_token="cleanup-1", label=label)

    def rollback(self, cleanup_token: str, **kw) -> RollbackReport:
        self.last = ("rollback", {"cleanup_token": cleanup_token})
        return RollbackReport(cleaned_ids=["x"], residual=0, duration_ms=1)


def _client(*, token: str | None = None) -> tuple[TestClient, _FakeAdapter, object]:
    adapter = _FakeAdapter()
    app = create_app(adapter=adapter, service_token=token)
    return TestClient(app), adapter, app


def test_probe_service_exposes_fastapi_pydantic_openapi_contract() -> None:
    client, _adapter, app = _client()
    schema = client.get("/openapi.json").json()
    assert schema["openapi"].startswith("3.")
    paths = schema["paths"]
    for path in (
        "/probe/v1/capability", "/probe/v1/query", "/probe/v1/retrieve",
        "/probe/v1/audit", "/probe/v1/inject", "/probe/v1/inject/rollback",
    ):
        assert path in paths
    components = schema["components"]["schemas"]
    for name in ("QueryRequest", "RetrieveRequest", "AuditRequest", "InjectRequest",
                 "RollbackRequest", "ProbeEnvelope"):
        assert name in components

    capability = client.get("/probe/v1/capability")
    assert capability.status_code == 200
    body = capability.json()
    assert body["ok"] is True
    assert "query" in body["data"]["probes"]
    assert app.state.probe_layer is not None


def test_probe_service_validates_with_pydantic_and_returns_protocol_error() -> None:
    client, _adapter, _app = _client()
    bad = client.post("/probe/v1/retrieve", json={"query": "x", "k": 101})
    assert bad.status_code == 200
    payload = bad.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == 1002
    assert payload["probe_version"] == "1.0.0"


def test_probe_service_routes_operations_through_adapter_layer() -> None:
    client, adapter, _app = _client()
    query = client.post("/probe/v1/query", json={"question": "hello", "trace": True})
    assert query.status_code == 200 and query.json()["ok"] is True
    assert query.json()["data"]["answer"] == "ok"
    assert adapter.last[0] == "query"

    retrieve = client.post("/probe/v1/retrieve", json={"query": "hello", "k": 5})
    assert retrieve.status_code == 200 and retrieve.json()["ok"] is True
    assert adapter.last[1]["k"] == 5

    audit = client.post("/probe/v1/audit", json={"scopes": ["corpus_stats"]})
    assert audit.status_code == 200 and audit.json()["ok"] is True
    assert adapter.last[0] == "audit"

    denied = client.post("/probe/v1/inject", json={
        "docs": [{"doc_id_hint": "d", "text": "t"}], "label": "l", "auth_token": "inject-secret",
    })
    assert denied.json()["ok"] is False and denied.json()["error"]["code"] == 3002

    injected = client.post(
        "/probe/v1/inject",
        headers={"X-Inject-Env": "test"},
        json={"docs": [{"doc_id_hint": "d", "text": "t"}], "label": "l",
              "auth_token": "inject-secret"},
    )
    assert injected.status_code == 200 and injected.json()["ok"] is True
    assert adapter.last[0] == "inject" and adapter.last[1]["auth_token"] == "inject-secret"

    rolled = client.post(
        "/probe/v1/inject/rollback", json={"cleanup_token": "cleanup-1"},
    )
    assert rolled.status_code == 200 and rolled.json()["ok"] is True
    assert adapter.last[1]["cleanup_token"] == "cleanup-1"


def test_probe_service_optional_service_bearer_auth() -> None:
    client, _adapter, _app = _client(token="service-secret")
    unauthorized = client.get("/probe/v1/capability")
    assert unauthorized.status_code == 200
    assert unauthorized.json()["ok"] is False
    assert unauthorized.json()["error"]["code"] == 3001
    authorized = client.get(
        "/probe/v1/capability", headers={"Authorization": "Bearer service-secret"},
    )
    assert authorized.status_code == 200 and authorized.json()["ok"] is True
