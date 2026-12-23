"""P0-8: startup liveness vs dependency readiness and bounded health probing."""
from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_control():
    spec = importlib.util.spec_from_file_location("release_control_p08", ROOT / "release" / "control.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


control = _load_control()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


class _HealthServer:
    def __init__(self, *, delay: float = 0.0, status: int = 200, fail_first: int = 0) -> None:
        self.delay = delay
        self.status = status
        self.fail_first = fail_first
        self.calls = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                outer.calls += 1
                if outer.delay:
                    time.sleep(outer.delay)
                code = 503 if outer.calls <= outer.fail_first else outer.status
                body = json.dumps({
                    "status": "ok", "health_kind": "liveness",
                    "live_ready": True, "missing_capabilities": [],
                }).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1/health"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_slow_7620ms_health_stays_within_one_shot_timeout() -> None:
    """The old 2 s per-request timeout turned a healthy 7.62 s server into START_FAILED."""
    with _HealthServer(delay=7.62) as server:
        result = control._wait_health(
            server.url, 20, request_timeout=10.0, retry_interval=0.1, max_attempts=5,
        )
        assert result["healthy"] is True, result
        assert result["failure_kind"] == "ok"
        assert result["attempts"] == 1
        assert result["elapsed_ms"] >= 7500
        assert result["request_timeout_s"] == 10.0
        assert result["startup_budget_s"] == 20.0


def test_normal_and_transient_failure_recover_with_retries() -> None:
    with _HealthServer(fail_first=2) as server:
        result = control._wait_health(
            server.url, 5, request_timeout=2.0, retry_interval=0.05, max_attempts=10,
        )
        assert result["healthy"] is True
        assert result["attempts"] == 3


def test_single_request_timeout_reports_timeout_not_success() -> None:
    with _HealthServer(delay=0.8) as server:
        result = control._wait_health(
            server.url, 0.8, request_timeout=0.2, retry_interval=0.05, max_attempts=10,
        )
        assert result["healthy"] is False
        assert result["failure_kind"] == "timeout"
        assert result["attempts"] >= 1
        assert result["request_timeout_s"] == 0.2


def test_connection_refused_and_http_error_are_distinguished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    refused = control._wait_health(
        f"http://127.0.0.1:{port}/api/v1/health", 0.8,
        request_timeout=0.3, retry_interval=0.05, max_attempts=5,
    )
    assert refused["healthy"] is False
    # On Windows a closed loopback port can surface as a timeout rather than
    # ECONNREFUSED; either way it is a transport failure, never healthy.
    assert refused["failure_kind"] in ("connection", "timeout")
    assert refused["attempts"] >= 1

    # Deterministic branch check: a connection error is classified separately
    # from a timeout even on hosts that map refused loopback to timeout.
    monkeypatch.setattr(control, "_http_probe", lambda url, timeout: (0, None, "connection"))
    mapped = control._wait_health(
        "http://127.0.0.1:9/health", 0.5, request_timeout=0.2,
        retry_interval=0.02, max_attempts=3,
    )
    assert mapped["failure_kind"] == "attempt_limit"
    assert mapped["attempts"] == 3 and mapped["last_error"] == "connection"
    monkeypatch.undo()

    with _HealthServer(status=503) as server:
        bad = control._wait_health(
            server.url, 0.8, request_timeout=0.5, retry_interval=0.05, max_attempts=100,
        )
        assert bad["healthy"] is False
        assert bad["failure_kind"] == "http_error"
        assert bad["last_status"] == 503


def test_attempt_limit_is_bounded_and_reported() -> None:
    with _HealthServer(status=503) as server:
        limited = control._wait_health(
            server.url, 5.0, request_timeout=0.5, retry_interval=0.05, max_attempts=1,
        )
        assert limited["healthy"] is False
        assert limited["attempts"] == 1
        assert limited["failure_kind"] == "attempt_limit"


def test_process_exit_fails_fast_before_budget() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    started = time.monotonic()
    result = control._wait_health(
        "http://127.0.0.1:9/health", 10.0, proc,
        request_timeout=1.0, retry_interval=0.1, max_attempts=10,
    )
    assert result["healthy"] is False
    assert result["failure_kind"] == "process_exited"
    assert result["exit_code"] == 0
    assert time.monotonic() - started < 3
