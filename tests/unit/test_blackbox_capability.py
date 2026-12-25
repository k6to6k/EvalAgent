"""黑盒适配器：配置了 capability 端点时必须真发 GET，能力声明以被测方为准。

对应《探针适配器组_对接EvalAgent.md》§8 P1：黑盒能力声明可能与被测方实际不符，
不能只信本地配置。
"""
from __future__ import annotations

import unittest

from fastapi import FastAPI

from openkb_eval.adapters.generic_http import HTTPJSONAdapter
from openkb_eval.testing.mocks.harness import ServerThread

CAPABILITY_PAYLOAD = {
    "ok": True,
    "probe_version": "1.2.0",
    "data": {
        "probes": ["query", "retrieve", "audit"],
        "modes": ["blackbox"],
        "scopes": ["corpus_stats", "changelog"],
        "probe_version": "1.2.0",
        "fields": {"tokens": "exact", "trace": False},
    },
}


def _app(payload: dict | None = None, *, fail: bool = False) -> FastAPI:
    app = FastAPI(title="capability stub")

    @app.get("/probe/v1/capability")
    def capability() -> dict:  # noqa: ANN202 - 测试桩
        if fail:
            raise RuntimeError("boom")
        return payload or CAPABILITY_PAYLOAD

    @app.post("/probe/v1/query")
    def query() -> dict:  # noqa: ANN202 - 测试桩
        return {"ok": True, "data": {"answer": "答案", "citations": []}}

    return app


class TestRemoteCapability(unittest.TestCase):
    def setUp(self) -> None:
        self._servers: list[ServerThread] = []
        self._adapters: list[HTTPJSONAdapter] = []

    def tearDown(self) -> None:
        for adapter in self._adapters:
            adapter.close()
        for server in self._servers:
            server.stop()

    def _adapter(self, *, app: FastAPI, capability: bool = True,
                 declared: list[str] | None = None,
                 modes: list[str] | None = None,
                 extra_endpoints: dict | None = None) -> HTTPJSONAdapter:
        server = ServerThread(app)
        self._servers.append(server)
        base_url = server.start()
        endpoints = {"query": {"method": "POST", "path": "/probe/v1/query",
                               "body": {"question": "{question}"}}}
        endpoints.update(extra_endpoints or {})
        if capability:
            endpoints["capability"] = {"method": "GET", "path": "/probe/v1/capability"}
        config = {
            "name": "stub",
            "base_url": base_url,
            "probes": declared or ["query", "retrieve", "audit"],
            "endpoints": endpoints,
            "retry": {"max_retries": 0},
        }
        if modes is not None:
            config["modes"] = modes
        adapter = HTTPJSONAdapter(config)
        self._adapters.append(adapter)
        return adapter

    def test_remote_probes_scopes_and_version_win(self) -> None:
        payload = {**CAPABILITY_PAYLOAD, "data": {**CAPABILITY_PAYLOAD["data"],
                                                  "modes": ["greybox"],
                                                  "scopes": ["corpus_stats", "changelog",
                                                             "embedding_version"]}}
        adapter = self._adapter(app=_app(payload=payload))
        manifest = adapter.capability()
        # 被测方没声明 retrieve？声明了；但本地没有 retrieve 端点 → 只保留能真正调的 query
        self.assertEqual(sorted(manifest.probes), ["query"])
        # 灰盒允许 corpus_stats / changelog / embedding_version 三个 scope
        self.assertEqual(list(manifest.scopes),
                         ["corpus_stats", "changelog", "embedding_version"])
        self.assertEqual(manifest.probe_version, "1.2.0")
        self.assertEqual(manifest.extra["capability_source"], "http")
        kinds = {d["kind"] for d in adapter.defects()}
        self.assertIn("remote_declares_probe_without_endpoint", kinds)

    def test_blackbox_trims_audit_probe_and_scopes(self) -> None:
        """黑盒模式不拿审计面：端点配了也要被裁掉，并留下证据。

        注意 `probe_not_allowed_by_mode` 只在"端点齐全但模式不允许"时触发——
        如果连端点都没配，会先报 declared_without_endpoint，那是另一个问题。
        """
        adapter = self._adapter(
            app=_app(), declared=["query", "retrieve", "audit"],
            extra_endpoints={"retrieve": {"method": "POST", "path": "/probe/v1/query",
                                          "body": {"query": "{query}"}},
                             "audit": {"method": "POST", "path": "/probe/v1/query",
                                       "body": {"scopes": "{scopes}"}}})
        manifest = adapter.capability()
        self.assertEqual(manifest.mode, "blackbox")
        self.assertEqual(sorted(manifest.probes), ["query", "retrieve"])
        self.assertEqual(list(manifest.scopes), [])
        self.assertIn("probe_not_allowed_by_mode", {d["kind"] for d in adapter.defects()})

    def test_remote_modes_and_fields_merged(self) -> None:
        adapter = self._adapter(app=_app(payload={**CAPABILITY_PAYLOAD, "data": {
            **CAPABILITY_PAYLOAD["data"],
            "modes": ["blackbox", "greybox"],
            "fields": {"tokens": "exact", "trace": True},
        }}))
        manifest = adapter.capability()
        self.assertIn("greybox", manifest.modes)
        self.assertTrue(manifest.has_field("trace"))
        self.assertEqual(manifest.extra["capability_source"], "http")

    def test_without_endpoint_uses_config(self) -> None:
        adapter = self._adapter(app=_app(), capability=False)
        manifest = adapter.capability()
        self.assertEqual(manifest.extra["capability_source"], "config")
        self.assertEqual(sorted(manifest.probes), ["query"])

    def test_major_version_mismatch_is_rejected(self) -> None:
        from openkb_eval.core.errors import VersionIncompatible

        adapter = self._adapter(app=_app(payload={**CAPABILITY_PAYLOAD, "data": {
            **CAPABILITY_PAYLOAD["data"], "probe_version": "2.0.0"}}))
        with self.assertRaises(VersionIncompatible):
            adapter.capability()

    def test_unreachable_endpoint_degrades_with_defect(self) -> None:
        adapter = self._adapter(app=_app(fail=True))
        manifest = adapter.capability()
        self.assertEqual(manifest.extra["capability_source"], "config")
        self.assertIn("capability_unreachable", {d["kind"] for d in adapter.defects()})


if __name__ == "__main__":
    unittest.main()
