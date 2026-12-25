"""F7 SKS 只读就绪检查：配置 fail-closed、失败分支、本地 fixture 成功路径、令牌不落盘。

成功路径只允许使用本文件内的回环 HTTP 测试服务；不访问任何真实 SKS、FastGPT、
外部网络或真实凭据。所有 401/403/超时/畸形响应均在 127.0.0.1 临时端口模拟。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from openkb_eval.evolve.sks_readiness import (
    EXAMPLE_CONFIG,
    evaluate_readiness,
    render_markdown,
    validate_config,
)
from openkb_eval.probes.capability import CapabilityManifest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "sks_readiness.py"
TOKEN_ENV = "OPENKB_EVAL_SKS_READ_TOKEN"
TOKEN = "f7-test-sentinel-token-DO-NOT-LEAK-7c1f"
CAPABILITY_PATH = "/probe/v1/capability"


def _envelope(
    *,
    probes: tuple[str, ...] = ("query", "retrieve"),
    modes: tuple[str, ...] = ("blackbox",),
    scopes: tuple[str, ...] = (),
    fields: dict[str, Any] | None = None,
    version: str = "1.0.0",
) -> dict[str, Any]:
    return {
        "ok": True,
        "probe_version": version,
        "data": {
            "probes": list(probes),
            "modes": list(modes),
            "probe_version": version,
            "scopes": list(scopes),
            "fields": dict(fields if fields is not None else {"citations": True, "refusal": "inferred"}),
            "source": "probe_endpoint",
        },
    }


class _LocalCapabilityServer:
    """测试专用的回环 HTTP fixture；只实现 GET capability，POST 一律 405 并记录。"""

    def __init__(
        self,
        *,
        envelope: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        status: int = 200,
        delay: float = 0.0,
        required_token: str | None = None,
    ) -> None:
        self.envelope = envelope
        self.raw_body = raw_body
        self.status = status
        self.delay = delay
        self.required_token = required_token
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0
        self.base_url = ""

    def __enter__(self) -> _LocalCapabilityServer:
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _respond(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def _record(self) -> None:
                fixture.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "x_probe_version": self.headers.get("X-Probe-Version"),
                    "x_request_id": self.headers.get("X-Request-ID"),
                })

            def do_GET(self) -> None:  # noqa: N802
                self._record()
                if fixture.delay:
                    time.sleep(fixture.delay)
                if self.path != CAPABILITY_PATH:
                    self._respond(404, b'{"error":"not found"}')
                    return
                if fixture.required_token is not None:
                    if self.headers.get("Authorization") != f"Bearer {fixture.required_token}":
                        self._respond(401, b'{"error":"unauthorized"}')
                        return
                if fixture.raw_body is not None:
                    body = fixture.raw_body
                else:
                    body = json.dumps(fixture.envelope or {}, ensure_ascii=False).encode("utf-8")
                self._respond(fixture.status, body)

            def do_POST(self) -> None:  # noqa: N802
                self._record()
                self._respond(405, b'{"error":"write methods are never expected"}')

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


def _config(base_url: str) -> dict[str, Any]:
    return {
        "schema_version": "sks-readiness/v1",
        "target": {"id": "sks", "display_name": "SKS loopback test fixture (tests only)"},
        "service": {
            "base_url": base_url,
            "auth": {"mode": "bearer_env", "token_env": TOKEN_ENV},
        },
        "contract": {
            "mode": "generic_probe_v1",
            "official_contract_supplied": True,
            "official_contract_ref": "TEST-FIXTURE-CONTRACT-REF",
            "authorization_ref": "TEST-FIXTURE-AUTH-REF",
        },
        "probe": {
            "capability_path": CAPABILITY_PATH,
            "timeout_ms": 1000,
            "expected_probe_version": "1.0.0",
        },
        "expect": {"required_probes": ["retrieve"], "required_modes": [], "required_scopes": []},
    }


def _write_config(tmp_path: Path, config: dict[str, Any], name: str = "sks_readiness.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _closed_port_url() -> str:
    # 该环境对 127.0.0.1/localhost 未监听端口可能表现为连接超时；0.0.0.0 是本地
    # 未指定地址，连接未监听端口会稳定走到 ConnectError，用于覆盖 UNREACHABLE 分支。
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    return f"http://0.0.0.0:{port}"


def _run_cli(args: list[str], env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop(TOKEN_ENV, None)
    env.update({
        "PYTHONPATH": str(ROOT / "src"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )


def _assert_token_free(*texts: str) -> None:
    for text in texts:
        assert TOKEN not in text


# ---------------------------------------------------------------------------
# 配置/前置：fail-closed，不联网
# ---------------------------------------------------------------------------

def test_example_config_is_fail_closed_and_network_free() -> None:
    report = evaluate_readiness(
        EXAMPLE_CONFIG, env={TOKEN_ENV: TOKEN}, generated_at="2026-12-24T00:00:00+00:00",
    )
    assert report["status"] == "NOT_CONFIGURED"
    assert report["exit_code"] == 2
    assert report["ready"] is False
    assert report["official_sks_onboarding_complete"] is False
    assert report["owner_qualification"] == "pending_owner_confirmation"
    assert report["read_only"] is True
    assert report["write_operations_performed"] == []
    assert report["probe"]["attempted"] is False
    assert report["network_attempted"] is False
    assert report["capabilities"] is None
    assert {
        "target.display_name", "service.base_url", "contract.official_contract_supplied",
        "contract.official_contract_ref", "contract.authorization_ref",
    } <= set(report["missing_prerequisites"])
    assert "PREREQUISITES_MISSING" in {item["code"] for item in report["blocked_reasons"]}
    assert report["service"]["token_configured"] is True  # 只记录布尔，不输出值
    text = json.dumps(report, ensure_ascii=False)
    _assert_token_free(text, render_markdown(report))


def test_missing_config_file_is_not_configured(tmp_path: Path) -> None:
    missing_path = tmp_path / "does-not-exist.json"
    report = evaluate_readiness(missing_path, env={TOKEN_ENV: TOKEN})
    assert report["status"] == "NOT_CONFIGURED"
    assert report["exit_code"] == 2
    assert report["probe"]["attempted"] is False
    assert report["missing_prerequisites"] == ["config:does-not-exist.json"]
    assert report["blocked_reasons"][0]["code"] == "CONFIG_MISSING"


def test_invalid_json_is_invalid_config_without_network(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{not valid json", encoding="utf-8")
    report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
    assert report["status"] == "INVALID_CONFIG"
    assert report["exit_code"] == 3
    assert report["probe"]["attempted"] is False
    assert report["validation_errors"] and "JSON 解析失败" in report["validation_errors"][0]


def test_unknown_contract_is_blocked_before_network(tmp_path: Path) -> None:
    with _LocalCapabilityServer(envelope=_envelope()) as server:
        config = _config(server.base_url)
        config["contract"]["mode"] = "sks_official_v9"
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "CONTRACT_UNKNOWN"
        assert report["exit_code"] == 2
        assert report["ready"] is False
        assert report["contract"]["mode"] == "sks_official_v9"
        assert report["contract"]["supported"] is False
        assert report["probe"]["attempted"] is False
        assert report["blocked_reasons"][0]["code"] == "CONTRACT_UNKNOWN"
        assert server.requests == []


@pytest.mark.parametrize(
    ("mutate", "expected_error"),
    [
        (lambda cfg: cfg["service"]["auth"].update({"token": "literal-token"}), "service.auth.token"),
        (lambda cfg: cfg["service"].update({"base_url": "http://kb.example.invalid"}), "service.base_url"),
        (
            lambda cfg: cfg["service"].update({"auth": {"mode": "none"}, "base_url": "https://kb.example.invalid"}),
            "service.auth.mode",
        ),
        (lambda cfg: cfg["expect"].update({"required_probes": ["inject"]}), "expect.required_probes"),
        (lambda cfg: cfg["expect"].update({"required_probes": ["query", "search"]}), "expect.required_probes"),
        (lambda cfg: cfg["expect"].update({"required_modes": ["hybrid"]}), "expect.required_modes"),
        (lambda cfg: cfg["expect"].update({"required_scopes": ["not-a-scope"]}), "expect.required_scopes"),
        (lambda cfg: cfg["probe"].update({"capability_path": "https://evil.example/capability"}), "probe.capability_path"),
        (lambda cfg: cfg["probe"].update({"timeout_ms": 50}), "probe.timeout_ms"),
        (lambda cfg: cfg["contract"].pop("official_contract_supplied"), "contract.official_contract_supplied"),
        (lambda cfg: cfg.update({"unexpected": True}), "config.unexpected"),
    ],
)
def test_invalid_config_is_blocked_without_network(
    tmp_path: Path, mutate: Any, expected_error: str,
) -> None:
    with _LocalCapabilityServer(envelope=_envelope()) as server:
        config = _config(server.base_url)
        mutate(config)
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "INVALID_CONFIG"
        assert report["exit_code"] == 3
        assert report["probe"]["attempted"] is False
        assert any(item.startswith(expected_error) for item in report["validation_errors"])
        assert server.requests == []


def test_missing_token_env_is_not_configured_without_network(tmp_path: Path) -> None:
    with _LocalCapabilityServer(envelope=_envelope()) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={})
        assert report["status"] == "NOT_CONFIGURED"
        assert report["exit_code"] == 2
        assert report["probe"]["attempted"] is False
        assert report["service"]["token_configured"] is False
        assert f"env:{TOKEN_ENV}" in report["missing_prerequisites"]
        assert "AUTH_ENV_MISSING" in {item["code"] for item in report["blocked_reasons"]}
        assert server.requests == []


def test_validate_config_reports_placeholder_missing_without_errors() -> None:
    raw = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    result = validate_config(raw)
    assert result["errors"] == []
    assert "service.base_url" in result["missing"]
    assert "contract.official_contract_ref" in result["missing"]
    # 原样例保持不变，避免某个测试意外写入真实值/令牌。
    assert raw["contract"]["official_contract_supplied"] is False
    assert set(raw["service"]["auth"]) == {"mode", "token_env"}
    assert raw["service"]["auth"]["token_env"] == TOKEN_ENV


# ---------------------------------------------------------------------------
# 网络/鉴权/超时/畸形响应失败分支
# ---------------------------------------------------------------------------

def test_unreachable_endpoint_is_fail_closed(tmp_path: Path) -> None:
    path = _write_config(tmp_path, _config(_closed_port_url()))
    report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
    assert report["status"] == "UNREACHABLE"
    assert report["exit_code"] == 4
    assert report["ready"] is False
    assert report["probe"]["attempted"] is True
    assert report["probe"]["attempts"] == 1
    assert report["probe"]["retries"] == 0
    assert report["error"]["code"] == "UNREACHABLE"
    assert report["error"]["kind"] == "connect_error"
    assert report["permission_hint"] is None
    assert report["write_operations_performed"] == []
    assert report["blocked_reasons"][0]["code"] == "UNREACHABLE"
    _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


def test_timeout_is_single_request_without_retry(tmp_path: Path) -> None:
    with _LocalCapabilityServer(envelope=_envelope(), delay=1.0) as server:
        config = _config(server.base_url)
        config["probe"]["timeout_ms"] = 150
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "TIMEOUT"
        assert report["exit_code"] == 4
        # 只计实际探测耗时（ProbeTransport 构造/httpx 客户端初始化不含在内）。
        assert report["probe"]["latency_ms"] < 900, report["probe"]["latency_ms"]
        assert report["probe"]["attempted"] is True
        assert report["probe"]["attempts"] == 1
        assert report["probe"]["retries"] == 0
        assert report["error"]["code"] == "TIMEOUT"
        assert report["error"]["kind"] in {"client_timeout", "connect_timeout"}
        assert len(server.requests) == 1  # 单次请求，无重试
        assert server.requests[0]["method"] == "GET"
        assert server.requests[0]["path"] == CAPABILITY_PATH
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


def test_http_401_is_auth_rejected_with_expired_hint_and_no_token_leak(tmp_path: Path) -> None:
    body = json.dumps({"error": f"token expired: {TOKEN}"}).encode("utf-8")
    with _LocalCapabilityServer(status=401, raw_body=body) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "AUTH_REJECTED"
        assert report["exit_code"] == 4
        assert report["error"]["http_status"] == 401
        assert report["error"]["server_signal"] == "expired_or_revoked"
        assert report["permission_hint"] is not None
        assert report["permission_hint"]["kind"] == "auth_rejected"
        assert report["permission_hint"]["possible_expired_or_revoked"] is True
        assert "过期" in report["permission_hint"]["message"]
        assert report["permission_hint"]["next_actions"]
        assert report["probe"]["http_status"] == 401
        assert len(server.requests) == 1
        assert server.requests[0]["authorization"] == f"Bearer {TOKEN}"
        serialized = json.dumps(report, ensure_ascii=False)
        _assert_token_free(serialized, render_markdown(report))


def test_http_403_is_permission_denied_with_permission_expired_hint(tmp_path: Path) -> None:
    body = json.dumps({"error": "read scope revoked or expired"}).encode("utf-8")
    with _LocalCapabilityServer(status=403, raw_body=body) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "PERMISSION_DENIED"
        assert report["exit_code"] == 4
        assert report["error"]["http_status"] == 403
        assert report["error"]["server_signal"] == "expired_or_revoked"
        assert report["permission_hint"] is not None
        assert report["permission_hint"]["kind"] == "permission_denied"
        assert report["permission_hint"]["possible_expired_or_revoked"] is True
        assert "权限可能已过期" in report["permission_hint"]["message"]
        assert len(server.requests) == 1
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


@pytest.mark.parametrize(
    ("error_code", "expected_status", "hint_kind"),
    [(3001, "AUTH_REJECTED", "auth_rejected"), (3002, "PERMISSION_DENIED", "permission_denied")],
)
def test_envelope_auth_errors_are_classified(
    tmp_path: Path, error_code: int, expected_status: str, hint_kind: str,
) -> None:
    envelope = {
        "ok": False,
        "probe_version": "1.0.0",
        "error": {"code": error_code, "message": "token expired or permission revoked", "retryable": False},
    }
    with _LocalCapabilityServer(envelope=envelope) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == expected_status
        assert report["exit_code"] == 4
        assert report["probe"]["http_status"] == 200  # 既有契约：业务错误仍 HTTP 200
        assert report["error"]["probe_error_code"] == error_code
        assert report["error"]["kind"] == "envelope"
        assert report["permission_hint"]["kind"] == hint_kind
        assert report["permission_hint"]["possible_expired_or_revoked"] is True
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


@pytest.mark.parametrize(
    ("label", "envelope", "raw_body"),
    [
        ("invalid_json", None, b"this is not json"),
        ("ok_true_data_not_object", {"ok": True, "probe_version": "1.0.0", "data": []}, None),
        (
            "missing_manifest_version",
            {"ok": True, "probe_version": "1.0.0", "data": {"probes": ["retrieve"]}},
            None,
        ),
        (
            "missing_envelope_version",
            {"ok": True, "data": {"probes": ["retrieve"], "probe_version": "1.0.0"}},
            None,
        ),
        (
            "missing_probes",
            {"ok": True, "probe_version": "1.0.0", "data": {"probe_version": "1.0.0"}},
            None,
        ),
        (
            "probes_wrong_type",
            {"ok": True, "probe_version": "1.0.0", "data": {"probes": "retrieve", "probe_version": "1.0.0"}},
            None,
        ),
        (
            "modes_wrong_type",
            {"ok": True, "probe_version": "1.0.0", "data": {"probes": ["retrieve"], "modes": "blackbox", "probe_version": "1.0.0"}},
            None,
        ),
    ],
)
def test_malformed_capability_responses_are_not_ready(
    tmp_path: Path, label: str, envelope: dict[str, Any] | None, raw_body: bytes | None,
) -> None:
    with _LocalCapabilityServer(envelope=envelope, raw_body=raw_body) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "CAPABILITY_MALFORMED", label
        assert report["exit_code"] == 4, label
        assert report["ready"] is False, label
        assert report["capabilities"] is None, label
        assert report["error"]["issues"], label
        assert len(server.requests) == 1, label
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


@pytest.mark.parametrize(
    ("top_version", "data_version"),
    [("2.0.0", "2.0.0"), ("1.0.0", "2.0.0"), ("2.0.0", "1.0.0")],
)
def test_protocol_version_mismatch_is_not_ready(
    tmp_path: Path, top_version: str, data_version: str,
) -> None:
    envelope = {
        "ok": True,
        "probe_version": top_version,
        "data": {"probes": ["retrieve"], "modes": ["blackbox"], "probe_version": data_version},
    }
    with _LocalCapabilityServer(envelope=envelope) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "PROTOCOL_VERSION_MISMATCH"
        assert report["exit_code"] == 4
        assert report["ready"] is False
        assert report["error"]["issues"]
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


def test_missing_expected_capabilities_is_incomplete_not_ready(tmp_path: Path) -> None:
    envelope = _envelope(probes=("query",), modes=("blackbox",), scopes=())
    with _LocalCapabilityServer(envelope=envelope) as server:
        config = _config(server.base_url)
        config["expect"] = {
            "required_probes": ["retrieve"],
            "required_modes": ["whitebox"],
            "required_scopes": ["embedding_version"],
        }
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(path, env={TOKEN_ENV: TOKEN})
        assert report["status"] == "CAPABILITY_INCOMPLETE"
        assert report["exit_code"] == 4
        assert report["ready"] is False
        capabilities = report["capabilities"]
        assert capabilities["probes"] == ["query"]
        assert capabilities["expectation"]["satisfied"] is False
        assert capabilities["expectation"]["missing_probes"] == ["retrieve"]
        assert capabilities["expectation"]["missing_modes"] == ["whitebox"]
        assert capabilities["expectation"]["missing_scopes"] == ["embedding_version"]
        assert len(report["error"]["issues"]) == 3
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


# ---------------------------------------------------------------------------
# 成功路径：仅显式回环测试服务 fixture
# ---------------------------------------------------------------------------

def test_success_path_only_with_local_test_server_fixture(tmp_path: Path) -> None:
    envelope = _envelope(
        probes=("query", "retrieve"), modes=("blackbox",),
        scopes=(), fields={"citations": True, "refusal": "inferred"},
    )
    # 先证明 fixture 载荷符合仓库既有 capability 契约，而不是自造协议。
    manifest = CapabilityManifest.from_payload(envelope["data"], source="test_fixture")
    assert manifest.probes == ["query", "retrieve"]
    assert manifest.modes == ["blackbox"]

    with _LocalCapabilityServer(envelope=envelope, required_token=TOKEN) as server:
        config = _config(server.base_url)
        config["expect"] = {
            "required_probes": ["query", "retrieve"],
            "required_modes": ["blackbox"],
            "required_scopes": [],
        }
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(
            path, env={TOKEN_ENV: TOKEN}, generated_at="2026-12-24T00:00:00+00:00",
        )
        assert report["status"] == "READY"
        assert report["exit_code"] == 0
        assert report["ready"] is True
        # READY 的边界：只代表通用只读前置检查，不代表官方 SKS 接入/甲方资格。
        assert report["official_sks_onboarding_complete"] is False
        assert report["owner_qualification"] == "pending_owner_confirmation"
        assert report["scope"] == "generic_read_only_prerequisite__not_official_sks_protocol"
        assert report["read_only"] is True
        assert report["write_operations_performed"] == []
        assert report["blocked_reasons"] == []
        assert report["error"] is None
        assert report["permission_hint"] is None
        assert report["network_attempted"] is True
        assert report["probe"]["attempted"] is True
        assert report["probe"]["http_status"] == 200
        assert report["probe"]["attempts"] == 1
        assert report["probe"]["retries"] == 0
        assert report["probe"]["request_id"].startswith("trace-")
        assert report["capabilities"]["probes"] == ["query", "retrieve"]
        assert report["capabilities"]["modes"] == ["blackbox"]
        assert report["capabilities"]["probe_version"] == "1.0.0"
        assert report["capabilities"]["expectation"]["satisfied"] is True
        assert isinstance(report["capabilities"]["declared_reachable_metrics"], list)
        # 仅一次 GET capability；从未调用 query/retrieve/audit/inject/rollback。
        assert len(server.requests) == 1
        request = server.requests[0]
        assert request["method"] == "GET"
        assert request["path"] == CAPABILITY_PATH
        assert request["authorization"] == f"Bearer {TOKEN}"
        assert request["x_probe_version"] == "1.0.0"
        assert request["x_request_id"] == report["probe"]["request_id"]
        assert all(item["method"] == "GET" for item in server.requests)

        rendered_json = json.dumps(report, ensure_ascii=False)
        rendered_markdown = render_markdown(report)
        _assert_token_free(rendered_json, rendered_markdown)
        assert "不是 SKS 官方协议" in rendered_markdown
        assert "**READY**" in rendered_markdown
        assert "通用只读前置就绪：是" in rendered_markdown
        assert "官方 SKS 接入完成：否" in rendered_markdown
        assert "本报告**不证明**" in rendered_markdown


def test_loopback_auth_none_is_supported_for_local_fixture(tmp_path: Path) -> None:
    envelope = _envelope(probes=("retrieve",), modes=("blackbox",))
    with _LocalCapabilityServer(envelope=envelope) as server:
        config = _config(server.base_url)
        config["service"]["auth"] = {"mode": "none"}
        path = _write_config(tmp_path, config)
        report = evaluate_readiness(path, env={})
        assert report["status"] == "READY"
        assert report["exit_code"] == 0
        assert report["service"]["auth_mode"] == "none"
        assert report["service"]["token_configured"] is None
        assert report["secrets"]["token_source"] is None
        assert report["network_attempted"] is True
        assert len(server.requests) == 1
        assert server.requests[0]["authorization"] is None
        _assert_token_free(json.dumps(report, ensure_ascii=False), render_markdown(report))


# ---------------------------------------------------------------------------
# CLI：JSON/Markdown、退出码、stdout/文件均不包含令牌
# ---------------------------------------------------------------------------

def test_cli_example_config_exits_2_and_outputs_are_token_free(tmp_path: Path) -> None:
    json_out = tmp_path / "example.json"
    md_out = tmp_path / "example.md"
    proc = _run_cli(
        [
            "--config", str(EXAMPLE_CONFIG),
            "--json-out", str(json_out), "--markdown-out", str(md_out),
        ],
        {TOKEN_ENV: TOKEN},
    )
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    assert report["status"] == "NOT_CONFIGURED"
    assert report["probe"]["attempted"] is False
    assert report["official_sks_onboarding_complete"] is False
    assert json.loads(json_out.read_text(encoding="utf-8"))["status"] == "NOT_CONFIGURED"
    markdown = md_out.read_text(encoding="utf-8")
    assert "NOT_CONFIGURED" in markdown and "不是 SKS 官方协议" in markdown
    _assert_token_free(proc.stdout, proc.stderr, json_out.read_text(encoding="utf-8"), markdown)

    md_proc = _run_cli(["--config", str(EXAMPLE_CONFIG), "--format", "markdown"], {TOKEN_ENV: TOKEN})
    assert md_proc.returncode == 2
    assert md_proc.stdout.startswith("# F7 SKS 只读就绪检查报告")
    _assert_token_free(md_proc.stdout, md_proc.stderr)


def test_cli_success_path_with_local_test_fixture(tmp_path: Path) -> None:
    envelope = _envelope(probes=("query", "retrieve"), modes=("blackbox",), scopes=())
    with _LocalCapabilityServer(envelope=envelope, required_token=TOKEN) as server:
        config = _config(server.base_url)
        config["expect"] = {
            "required_probes": ["query", "retrieve"],
            "required_modes": ["blackbox"],
            "required_scopes": [],
        }
        path = _write_config(tmp_path, config)
        json_out = tmp_path / "ready.json"
        md_out = tmp_path / "ready.md"
        proc = _run_cli(
            [
                "--config", str(path), "--format", "json",
                "--json-out", str(json_out), "--markdown-out", str(md_out),
            ],
            {TOKEN_ENV: TOKEN},
        )
        assert proc.returncode == 0, proc.stderr
        report = json.loads(proc.stdout)
        assert report["status"] == "READY"
        assert report["ready"] is True
        assert report["official_sks_onboarding_complete"] is False
        assert report["owner_qualification"] == "pending_owner_confirmation"
        assert len(server.requests) == 1
        assert server.requests[0]["method"] == "GET"
        assert server.requests[0]["path"] == CAPABILITY_PATH
        markdown = md_out.read_text(encoding="utf-8")
        assert "READY" in markdown and "不是 SKS 官方协议" in markdown
        _assert_token_free(
            proc.stdout, proc.stderr, json_out.read_text(encoding="utf-8"), markdown,
        )


def test_cli_permission_failure_exits_4_and_outputs_are_token_free(tmp_path: Path) -> None:
    body = json.dumps({"error": f"permission expired; token={TOKEN}"}).encode("utf-8")
    with _LocalCapabilityServer(status=403, raw_body=body) as server:
        path = _write_config(tmp_path, _config(server.base_url))
        json_out = tmp_path / "denied.json"
        md_out = tmp_path / "denied.md"
        proc = _run_cli(
            [
                "--config", str(path),
                "--json-out", str(json_out), "--markdown-out", str(md_out),
            ],
            {TOKEN_ENV: TOKEN},
        )
        assert proc.returncode == 4, proc.stderr
        report = json.loads(proc.stdout)
        assert report["status"] == "PERMISSION_DENIED"
        assert report["permission_hint"]["possible_expired_or_revoked"] is True
        assert report["permission_hint"]["kind"] == "permission_denied"
        assert report["official_sks_onboarding_complete"] is False
        _assert_token_free(
            proc.stdout, proc.stderr, json_out.read_text(encoding="utf-8"),
            md_out.read_text(encoding="utf-8"),
        )


def test_cli_help_mentions_boundary_and_exit_codes() -> None:
    proc = _run_cli(["--help"])
    assert proc.returncode == 0, proc.stderr
    text = proc.stdout.replace("\n", " ")
    assert "NOT the official SKS protocol" in text
    assert "不是 SKS 官方协议" in text
    assert "NOT_CONFIGURED" in text and "CONTRACT_UNKNOWN" in text and "READY" in text
    assert "INVALID_CONFIG" in text
