"""U3/U4: unified probe client, env/token compatibility, CLI identity."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openkb_eval.evolve import live_services
from openkb_eval.metric_driver.pipeline_bridge import OurProbeClient
from openkb_eval.probe_service import ProbeServiceClient

ROOT = Path(__file__).resolve().parents[2]


def _runner_module():
    path = ROOT / "scripts" / "metrics_run_adapter.py"
    spec = importlib.util.spec_from_file_location("b_local_metrics_run_adapter", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _args(**overrides):
    base = dict(
        adapter="probe", adapter_id="", target_id="", base_url="http://127.0.0.1:8110",
        token="", kb="", config="", formal=False,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_probe_timeouts_env_override_for_tailnet_remote(monkeypatch) -> None:
    """Real Tailscale-delivered 8110 can exceed the 1s local default."""
    monkeypatch.setenv("OPENKB_EVAL_PROBE_CAPABILITY_TIMEOUT_MS", "12345")
    monkeypatch.setenv("OPENKB_EVAL_PROBE_RETRIEVE_TIMEOUT_MS", "23456")
    module = _runner_module()
    timeouts = module._probe_timeouts()
    assert timeouts.capability_ms == 12345
    assert timeouts.retrieve_ms == 23456
    adapter = module.build_adapter(_args(adapter="probe"))
    assert adapter._client.transport.timeouts.capability_ms == 12345


@pytest.fixture(autouse=True)
def _clean_probe_env(monkeypatch):
    for name in (
        "OPENKB_EVAL_PROBE_TOKEN", "OPENKB_EVAL_PROBE_SERVICE_TOKEN",
        "OPENKB_EVALAGENT_PROBE_TOKEN", "OPENKB_EVAL_PROBE_SERVICE_URL",
        "OPENKB_EVAL_INJECT_AUTH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def test_new_and_legacy_probe_token_env_are_accepted(monkeypatch) -> None:
    mod = _runner_module()
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_TOKEN", "new-secret")
    client = mod.build_adapter(_args(adapter="probe"))
    try:
        assert isinstance(client, ProbeServiceClient)
        assert client._client.transport._token == "new-secret"
        assert client.base_url == "http://127.0.0.1:8110"
    finally:
        client.close()

    # In a subprocess boundary the historical OPENKB_EVAL_PROBE_TOKEN is the
    # more specific value and wins over a process-wide service token.
    monkeypatch.setenv("OPENKB_EVAL_PROBE_TOKEN", "old-secret")
    client = mod.build_adapter(_args(adapter="probe"))
    try:
        assert client._client.transport._token == "old-secret"
    finally:
        client.close()
    monkeypatch.delenv("OPENKB_EVAL_PROBE_TOKEN")
    monkeypatch.delenv("OPENKB_EVAL_PROBE_SERVICE_TOKEN")
    monkeypatch.setenv("OPENKB_EVALAGENT_PROBE_TOKEN", "agent-secret")
    client = mod.build_adapter(_args(adapter="probe"))
    try:
        assert client._client.transport._token == "agent-secret"
    finally:
        client.close()


def test_fg_whitebox_uses_env_probe_url_and_keeps_name(monkeypatch) -> None:
    mod = _runner_module()
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_URL", "http://127.0.0.1:8110")
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_TOKEN", "svc")
    client = mod.build_adapter(_args(adapter="fg_whitebox", target_id="fastgpt"))
    try:
        assert isinstance(client, ProbeServiceClient)
        assert client.name == "fg_whitebox"
        assert client.base_url == "http://127.0.0.1:8110"
    finally:
        client.close()


def test_resolve_identity_explicit_declared_conflict_and_formal_fail_closed() -> None:
    mod = _runner_module()
    adapter = SimpleNamespace(config={"sut": {"name": "fastgpt"}})
    assert mod.resolve_identity(_args(adapter_id="fg_whitebox", target_id="fastgpt"), adapter) == (
        "fg_whitebox", "fastgpt",
    )
    assert mod.resolve_identity(_args(adapter="probe", target_id="fastgpt"), SimpleNamespace()) == (
        "probe", "fastgpt",
    )
    # non-formal diagnostic may retain unknown; formal may not.
    assert mod.resolve_identity(_args(adapter="probe"), SimpleNamespace()) == ("probe", "unknown")
    with pytest.raises(SystemExit, match="明确目标身份"):
        mod.resolve_identity(_args(adapter="probe", formal=True), SimpleNamespace())
    with pytest.raises(SystemExit, match="目标身份冲突"):
        mod.resolve_identity(_args(target_id="wiki_zh"), adapter)


def test_cli_help_exposes_identity_flags() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / "metrics_run_adapter.py"), "--help"],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "--adapter-id" in proc.stdout and "--target-id" in proc.stdout


def test_probe_service_client_defaults_token_from_new_env(monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_TOKEN", "service-secret")
    client = ProbeServiceClient("http://127.0.0.1:8110/", inject_token="inj", kb="kb1")
    try:
        assert client.probe_layer is client
        assert client._client.transport._token == "service-secret"
        assert client._client.kb == "kb1"
        assert client.inject_token == "inj"
    finally:
        client.close()


def test_live_services_probe_url_and_token_env_fallbacks(monkeypatch) -> None:
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_URL", "http://127.0.0.1:8110")
    monkeypatch.setenv("OPENKB_EVAL_PROBE_SERVICE_TOKEN", "svc-fallback")
    services = SimpleNamespace(probe=SimpleNamespace(base_url="", token_env=""))
    assert live_services._effective_probe_base_url(services) == "http://127.0.0.1:8110"
    assert live_services._effective_probe_token(services) == "svc-fallback"

    explicit = SimpleNamespace(probe=SimpleNamespace(
        base_url="http://127.0.0.1:8120", token_env="EXPLICIT_PROBE_TOKEN",
    ))
    monkeypatch.setenv("EXPLICIT_PROBE_TOKEN", "explicit-secret")
    assert live_services._effective_probe_base_url(explicit) == "http://127.0.0.1:8120"
    assert live_services._effective_probe_token(explicit) == "explicit-secret"


def test_refusal_fallback_accepts_standard_field_without_normalizer() -> None:
    client = object.__new__(OurProbeClient)
    client._adapter = SimpleNamespace()  # ProbeServiceClient/OpenKBAdapter without normalizer
    assert client._refusal_field_present({"refusal": False}) is True
    assert client._refusal_field_present({"refusal_reason": "none"}) is False
    assert client._refusal_field_present({"answer": "hello"}) is False
    assert client._refusal_field_present("not-a-dict") is False
