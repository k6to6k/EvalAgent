import secrets
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from openkb_eval.probes.http_api import create_probe_app
from openkb_eval.testing.l1.conftest import ReferenceAdapter


def test_http_probe_contract_and_validation():
    key = secrets.token_hex(32)
    backend = ReferenceAdapter(True)
    with pytest.raises(ValueError):
        create_probe_app(backend.call, backend.http_handshake, bearer=key, operation_token=key)
    dispatch = Mock(wraps=backend.call)
    handshake = Mock(wraps=backend.http_handshake)
    app = create_probe_app(
        dispatch, handshake, bearer=key, operation_token=backend.token, test_environment=True
    )
    base = "/probe/v1/"
    with TestClient(app) as client:
        assert client.get(base + "capability").status_code == 401
        client.headers["Authorization"] = "Bearer " + key
        assert client.get(base + "capability").json()["ok"]
        handshake.side_effect = ValueError("private")
        assert client.get(base + "capability").json()["error"]["code"] == 2003

        def send(path, **kw):
            return client.post(base + path, json=kw).json()

        assert send("query", question="answerable", trace=True)["ok"]
        assert send("retrieve", query="test", k=10)["ok"]
        assert send("retrieve", query="test", k=101)["error"]["code"] == 1002
        assert send("retrieve", query="test", k=1, filters={"invalid": 1})["error"]["code"] == 1002
        assert send("audit", scopes=["corpus_stats"])["ok"]
        assert send("audit", scopes=["unknown"])["error"]["code"] == 1002
        assert send("audit", scopes=["extraction"])["error"]["code"] == 1002
        assert (
            send(
                "audit", scopes=["extraction"], target={"corpus_id": "id", "text_digest": "invalid"}
            )["error"]["code"]
            == 1002
        )
        docs = [{"doc_id_hint": "test", "text": "test"}]
        assert send("inject", docs=docs, label="test")["error"]["code"] == 3001
        result = send("inject", docs=docs, label="test", auth_token=backend.token)
        token = result["data"]["cleanup_token"]
        assert send("inject:rollback", cleanup_token=token)["error"]["code"] == 3001
        client.headers["X-Operation-Token"] = backend.token
        assert send("inject:rollback", cleanup_token=token)["data"]["residual"] == 0
        dispatch.side_effect = RuntimeError("private")
        assert send("query", question="q")["error"]["code"] == 2003
        dispatch.side_effect = None
        dispatch.return_value = {
            "ok": True,
            "probe_version": backend.version,
            "data": {"corpus_stats": {"entries": 2}},
        }
        assert send("audit", scopes=["corpus_stats"], page_size=8000, since="2026-01-01T00:00:00Z")[
            "ok"
        ]
        assert dispatch.call_args.kwargs["page_size"] == 5000
