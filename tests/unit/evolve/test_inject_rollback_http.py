"""inject / rollback HTTP 客户端调用链（MockTransport，不发真实网络请求）。"""
from __future__ import annotations

import json

import httpx
import pytest

from openkb_eval.agent_core.errors import ToolCallFailed
from openkb_eval.agent_core.tool_result import ProbeErrorCode
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport


_CAP = {
    "ok": True, "probe_version": "1.0.0",
    "data": {
        "probes": ["query", "retrieve", "audit", "inject", "rollback"],
        "modes": ["whitebox"], "probe_version": "1.0.0",
    },
}


def _transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _probe(inject_token: str | None, handler) -> HttpxReadOnlyProbeTransport:
    return HttpxReadOnlyProbeTransport(
        "http://probe.test", "probe-token", is_mock=False,
        transport=_transport(handler), inject_token=inject_token,
    )


def _cap_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=_CAP)


def test_inject_success_saves_cleanup_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_CAP)
        if request.url.path.endswith("/inject"):
            assert request.headers.get("X-Inject-Env") == "test"
            body = json.loads(request.content)
            assert body["auth_token"] == "inj-token"
            return httpx.Response(200, json={
                "ok": True, "probe_version": "1.0.0",
                "data": {"accepted_ids": ["d1"], "rejected": [], "cleanup_token": "cln-1"},
            })
        raise AssertionError(f"unexpected {request.url.path}")

    probe = _probe("inj-token", handler)
    tool = probe.bind_tool("probe.inject", evidence_writer=lambda _o: "file://x")
    out = tool.invoke({"docs": [{"text": "x"}], "label": "l1"})
    assert out.ok
    assert out.payload["cleanup_token"] == "cln-1"
    assert out.payload["accepted_ids"] == ["d1"]


def test_rollback_uses_cleanup_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_CAP)
        if request.url.path.endswith("/rollback"):
            body = json.loads(request.content)
            assert body == {"cleanup_token": "cln-1"}
            return httpx.Response(200, json={
                "ok": True, "probe_version": "1.0.0",
                "data": {"cleaned_ids": ["d1"], "residual": 0},
            })
        raise AssertionError(f"unexpected {request.url.path}")

    probe = _probe(None, handler)
    tool = probe.bind_tool("probe.rollback", evidence_writer=lambda _o: "file://x")
    out = tool.invoke({"cleanup_token": "cln-1"})
    assert out.ok
    assert out.payload["residual"] == 0


def test_inject_missing_token_rejected() -> None:
    probe = _probe(None, _cap_handler)
    tool = probe.bind_tool("probe.inject", evidence_writer=lambda _o: "file://x")
    with pytest.raises(ToolCallFailed) as exc:
        tool.invoke({"docs": [{"text": "x"}], "label": "l1"})
    assert exc.value.error_code == "INJECT_TOKEN_MISSING"


def test_inject_remote_failure_not_fake_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_CAP)
        if request.url.path.endswith("/inject"):
            return httpx.Response(200, json={
                "ok": False, "probe_version": "1.0.0",
                "error": {"code": 3002, "message": "policy rejected"},
            })
        raise AssertionError(f"unexpected {request.url.path}")

    probe = _probe("inj-token", handler)
    tool = probe.bind_tool("probe.inject", evidence_writer=lambda _o: "file://x")
    with pytest.raises(ToolCallFailed):
        tool.invoke({"docs": [{"text": "x"}], "label": "l1"})


def test_inject_missing_cleanup_token_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_CAP)
        if request.url.path.endswith("/inject"):
            return httpx.Response(200, json={
                "ok": True, "probe_version": "1.0.0",
                "data": {"accepted_ids": ["d1"], "rejected": []},
            })
        raise AssertionError(f"unexpected {request.url.path}")

    probe = _probe("inj-token", handler)
    tool = probe.bind_tool("probe.inject", evidence_writer=lambda _o: "file://x")
    with pytest.raises(ToolCallFailed):
        tool.invoke({"docs": [{"text": "x"}], "label": "l1"})


def test_read_only_probes_unaffected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/capability"):
            return httpx.Response(200, json=_CAP)
        if request.url.path.endswith("/retrieve"):
            return httpx.Response(200, json={
                "ok": True, "probe_version": "1.0.0",
                "data": {"chunks": [], "scored": True, "latency_ms": 1},
            })
        raise AssertionError(f"unexpected {request.url.path}")

    probe = _probe(None, handler)
    tool = probe.bind_tool("probe.retrieve", evidence_writer=lambda _o: "file://x")
    out = tool.invoke({"query": "x", "k": 2})
    assert out.ok
