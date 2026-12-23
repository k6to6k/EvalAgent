"""inject / rollback 探针接入：契约、成对授权与安全门禁。"""
from __future__ import annotations

import pytest

from openkb_eval.agent_core.agent_settings import ActionSettings, AgentSettings
from openkb_eval.agent_core.errors import ToolCallRejected
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.demo import _authorized_tools
from openkb_eval.evolve.tools.mock_tools import (
    INJECT_SPEC,
    ROLLBACK_SPEC,
    UnimplementedInjectTool,
    UnimplementedRollbackTool,
)
from openkb_eval.evolve.tools.probe_protocol import build_probe_request


def test_inject_request_has_test_env_header() -> None:
    req = build_probe_request(
        "probe.inject", {"docs": [{"text": "x"}], "label": "l1", "auth_token": "t"},
    )
    assert req.method == "POST"
    assert req.path == "/probe/v1/inject"
    assert dict(req.headers) == {"X-Inject-Env": "test"}
    body = req.body()
    assert body is not None and body["auth_token"] == "t" and body["label"] == "l1"


def test_inject_requires_auth_token() -> None:
    with pytest.raises(ToolCallRejected):
        build_probe_request("probe.inject", {"docs": [{"text": "x"}], "label": "l1"})


def test_rollback_request_uses_cleanup_token() -> None:
    req = build_probe_request("probe.rollback", {"cleanup_token": "cln-1"})
    assert req.method == "POST"
    assert req.path == "/probe/v1/inject/rollback"
    assert req.body() == {"cleanup_token": "cln-1"}


def test_rollback_requires_cleanup_token() -> None:
    with pytest.raises(ToolCallRejected):
        build_probe_request("probe.rollback", {"cleanup_token": ""})


def test_authorized_tools_pair() -> None:
    settings = AgentSettings(action=ActionSettings(inject_enabled=True))
    assert _authorized_tools(settings) == frozenset({"probe.inject", "probe.rollback"})


def test_authorized_tools_disabled_by_default() -> None:
    assert _authorized_tools(AgentSettings()) == frozenset()


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(UnimplementedInjectTool())
    reg.register(UnimplementedRollbackTool())
    return reg


def test_pair_authorization_rejects_inject_without_rollback() -> None:
    reg = _registry()
    # 只授权 inject、不授权 rollback → 成对校验失败，禁止注入。
    with pytest.raises(ToolCallRejected) as exc:
        reg.check_callable(
            "probe.inject", {"docs": [{"text": "x"}], "label": "l1", "auth_token": "t"},
            operation_authorized=True,
            authorized_tools=frozenset({"probe.inject"}),
        )
    assert "不成对" in str(exc.value) or "PAIR" in str(exc.value)


def test_pair_authorization_allows_both() -> None:
    reg = _registry()
    spec = reg.check_callable(
        "probe.inject", {"docs": [{"text": "x"}], "label": "l1", "auth_token": "t"},
        operation_authorized=True,
        authorized_tools=frozenset({"probe.inject", "probe.rollback"}),
    )
    assert spec is INJECT_SPEC


def test_inject_denied_without_operation_auth() -> None:
    reg = _registry()
    # 未获操作授权（inject_enabled 未开）→ 即便授权集合成对也拒绝。
    with pytest.raises(ToolCallRejected):
        reg.check_callable(
            "probe.inject", {"docs": [{"text": "x"}], "label": "l1", "auth_token": "t"},
            operation_authorized=False,
            authorized_tools=frozenset({"probe.inject", "probe.rollback"}),
        )
