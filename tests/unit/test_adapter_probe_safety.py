"""F6：「测试连通」端点的 SSRF 护栏、令牌不回显与错误语义回归。

原始 6 项 tests/unit/test_adapter_probe.py 原样保留；本文件只补充安全边界。
所有网络目标都是本机回环临时 HTTP 服务器或未发起连接即被拒绝的地址。
"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fastapi.testclient import TestClient

from openkb.service import app


def _serve(
    status: int = 200,
    body: bytes = b'{"ok": true}',
    *,
    content_type: str = "application/json",
    extra_headers: dict[str, str] | None = None,
) -> tuple[ThreadingHTTPServer, str, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            seen.append({
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "host": self.headers.get("Host"),
            })
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args: Any) -> None:  # 静音
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", seen


def _stop(server: ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


class TestAdapterProbeSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def _post(self, base_url: str, **extra: Any):
        return self.client.post("/ui/api/adapters/probe",
                                json={"base_url": base_url, **extra})

    def test_rejects_non_http_schemes(self) -> None:
        for url in (
            "ftp://127.0.0.1:21/",
            "file:///etc/passwd",
            "gopher://127.0.0.1:70/_x",
            "javascript:alert(1)",
            "data:text/plain,hello",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._post(url).status_code, 400)

    def test_rejects_userinfo_and_query_or_fragment(self) -> None:
        for url in (
            "http://user:pass@127.0.0.1:9/",
            "http://127.0.0.1:9/?token=leak",
            "http://127.0.0.1:9/#frag",
            "http://127.0.0.1:0/",
            "http://127.0.0.1:99999/",
            "http:///nohost",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._post(url).status_code, 400)

    def test_rejects_remote_plain_http(self) -> None:
        """远程目标必须 HTTPS；明文 HTTP 仅限本机回环（与裁判客户端同一策略）。"""
        res = self._post("http://93.184.216.34/")
        self.assertEqual(res.status_code, 400)
        self.assertIn("HTTPS", res.json()["detail"])

    def test_rejects_metadata_link_local_and_private_targets(self) -> None:
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "https://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/",
            "https://10.0.0.1/",
            "http://192.168.1.1/",
            "https://192.168.1.1/",
            "http://100.64.0.1/",
            "http://0.0.0.0:9/",
            "https://[fe80::1]/",
            "https://[fd00::1]/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self._post(url).status_code, 400)

    def test_redirect_is_not_followed(self) -> None:
        server, url, seen = _serve(
            302, b"", extra_headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )
        try:
            res = self._post(url)
        finally:
            _stop(server)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 302)
        self.assertEqual(data["kind"], "redirect")
        self.assertEqual(len(seen), 1, "只允许请求原始回环地址，不得跟随重定向")

    def test_token_forwarded_but_not_echoed(self) -> None:
        server, url, seen = _serve()
        token = "f6-secret-token-must-not-leak"
        try:
            res = self._post(url, token=token)
        finally:
            _stop(server)
        data = res.json()
        self.assertTrue(data["reachable"])
        self.assertEqual(seen[0]["authorization"], f"Bearer {token}")
        self.assertNotIn(token, res.text)

    def test_403_hint_mentions_auth(self) -> None:
        server, url, _ = _serve(403)
        try:
            data = self._post(url).json()
        finally:
            _stop(server)
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 403)
        self.assertEqual(data["kind"], "auth")
        self.assertIn("鉴权", data["hint"])

    def test_500_is_reachable_but_reported_as_server_error(self) -> None:
        server, url, _ = _serve(500, b'{"ok": false}')
        try:
            data = self._post(url).json()
        finally:
            _stop(server)
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 500)
        self.assertEqual(data["kind"], "server")
        self.assertIn("服务端异常", data["hint"])

    def test_200_non_json_is_not_reported_as_ok_json(self) -> None:
        server, url, _ = _serve(200, b"<html>not json</html>", content_type="text/html")
        try:
            data = self._post(url).json()
        finally:
            _stop(server)
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 200)
        self.assertFalse(data["is_json"])
        self.assertEqual(data["kind"], "non_json")
        self.assertTrue(data["hint"])

    def test_oversized_response_is_capped(self) -> None:
        server, url, _ = _serve(200, b'{"ok": true, "padding": "' + b"x" * (300 * 1024) + b'"}')
        try:
            data = self._post(url).json()
        finally:
            _stop(server)
        self.assertTrue(data["reachable"])
        self.assertEqual(data["kind"], "response_too_large")
        self.assertFalse(data["is_json"])

    def test_3001_error_envelope_hints_auth_and_is_not_ok(self) -> None:
        payload = json.dumps({"ok": False, "error": {
            "code": 3001, "message": "AUTH_FAILED", "retryable": False,
        }}).encode()
        server, url, _ = _serve(200, payload)
        try:
            data = self._post(url).json()
        finally:
            _stop(server)
        self.assertTrue(data["reachable"])
        self.assertTrue(data["is_json"])
        self.assertEqual(data["status"], 200)
        self.assertEqual(data["kind"], "error_envelope")
        self.assertEqual(data["error_message"], "AUTH_FAILED")
        self.assertIn("错误包络", data["hint"])
        self.assertIn("鉴权", data["hint"])

    def test_loopback_http_is_allowed(self) -> None:
        server, url, _ = _serve()
        try:
            res = self._post(url)
        finally:
            _stop(server)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["reachable"])
        self.assertEqual(data["kind"], "ok")
        self.assertTrue(data["is_json"])


if __name__ == "__main__":
    unittest.main()
