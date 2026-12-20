"""「测试连通」接口：地址合法性、网络失败、可达但需要鉴权 / 路径不对。"""
from __future__ import annotations

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient
from openkb.service import app


class _Handler(BaseHTTPRequestHandler):
    status = 200
    body = b'{"ok": true}'

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args) -> None:  # 静音
        return


def _serve(status: int) -> tuple[ThreadingHTTPServer, str]:
    handler = type("H", (_Handler,), {"status": status})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class TestAdapterProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def test_rejects_bad_scheme(self) -> None:
        res = self.client.post("/ui/api/adapters/probe", json={"base_url": "ftp://x.example.com"})
        self.assertEqual(res.status_code, 400)

    def test_unreachable_reports_network_failure(self) -> None:
        res = self.client.post("/ui/api/adapters/probe",
                               json={"base_url": "http://127.0.0.1:1"})
        data = res.json()
        self.assertFalse(data["reachable"])
        self.assertIn(data["kind"], {"network", "timeout"})
        self.assertTrue(data["hint"])

    def test_reachable_json(self) -> None:
        server, url = _serve(200)
        try:
            data = self.client.post("/ui/api/adapters/probe", json={"base_url": url}).json()
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 200)
        self.assertTrue(data["is_json"])

    def test_401_hints_auth(self) -> None:
        server, url = _serve(401)
        try:
            data = self.client.post("/ui/api/adapters/probe", json={"base_url": url}).json()
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 401)
        self.assertIn("鉴权", data["hint"])

    def test_404_hints_path(self) -> None:
        server, url = _serve(404)
        try:
            data = self.client.post("/ui/api/adapters/probe", json={"base_url": url}).json()
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(data["reachable"])
        self.assertEqual(data["status"], 404)
        self.assertIn("/api/v1", data["hint"])

    def test_error_envelope_is_not_reported_as_ok(self) -> None:
        """本仓探针用 HTTP 200 + ok:false 报错，只看状态码会误判为正常。"""
        payload = b'{"ok": false, "error": {"code": 3001, "message": "AUTH_FAILED"}}'
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     type("H", (_Handler,), {"status": 200, "body": payload}))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            data = self.client.post("/ui/api/adapters/probe", json={"base_url": url}).json()
        finally:
            server.shutdown()
            server.server_close()
        self.assertTrue(data["reachable"])
        self.assertTrue(data["error_message"])
        self.assertIn("错误包络", data["hint"])


if __name__ == "__main__":
    unittest.main()
