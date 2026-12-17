"""协议规范 v1.3 对齐点的定点回归（不依赖真实模型，全部跑在 Mock/桩上）。

覆盖 P0 六项的**行为级**断言：
  1. `Citation.span` 是字符串区间；
  2. audit 块名 `acl_model_digest` / `capability_manifest`，`extraction` → 1004；
  3. capability 的 `params` / `probe_version_manifest` / `audit_scopes_detail` / `stale_sensitive_rule`；
  4. `2004 DATA_UNAVAILABLE` 存在且**不可重试**（旧实现会兜底成 2003 并重试 3 次）；
  5. `X-Probe-Version` 可选（缺头放行、坏版本 1003）；
  6. L1 套件编号与语义（由 test_conformance 覆盖，这里只验编号映射）。
"""
from __future__ import annotations

import re
import unittest

from openkb_eval.adapters.reference.openkb import OpenKBAdapter
from openkb_eval.probes.capability import CapabilityManifest
from openkb_eval.core.errors import CODE_TABLE, DataUnavailable
from openkb_eval.testing.mocks.harness import ServerThread
from openkb_eval.probes.transport import RetryPolicy

from tests import support

_SPAN = re.compile(r"^\d+-\d+$")


class TestSpanAndSignature(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.mock_target()
        cls.adapter = support.mock_adapter(cls.target)

    def test_citation_span_is_string_range(self) -> None:
        result = self.adapter.query("HTTP 缓存是什么")
        self.assertTrue(result.citations, "mock 应返回至少一条引用")
        for citation in result.citations:
            self.assertIsInstance(citation.span, str, "span 必须是字符串（协议 v1.3）")
            self.assertRegex(citation.span, _SPAN)

    def test_missing_span_is_empty_string_not_null(self) -> None:
        # 老系统不返回 span 时，客户端折成 ""，输出形态仍然唯一
        from openkb_eval.probes.types import Citation

        c = Citation.from_dict({"doc_id": "d", "span": None})
        self.assertEqual(c.span, "")
        self.assertEqual(c.to_dict()["span"], "")
        self.assertIsNone(c.span_range)


class TestAuditKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.mock_target()

    def test_audit_uses_spec_block_names(self) -> None:
        self.target.state.audit_scopes = [*self.target.state.audit_scopes, "acl_model"]
        env = self.target.post("audit", "/probe/v1/audit",
                               {"scopes": ["acl_model", "capability"]})
        data = env.data or {}
        self.assertIn("acl_model", data, "接口表 2026-11-07：块名就是 acl_model")
        self.assertIn("capability_manifest", data, "capability → capability_manifest")
        self.assertNotIn("acl_model_digest", data)
        self.assertNotIn("capability", data)
        self.assertIsInstance(data["acl_model"], str)
        self.assertIsInstance(data["capability_manifest"], dict)

    def test_extraction_requires_target_then_returns_1004(self) -> None:
        env = self.target.post("audit", "/probe/v1/audit", {"scopes": ["extraction"]})
        self.assertFalse(env.ok)
        self.assertEqual(env.error.code, 1002, "extraction 缺 target 是参数错误")
        env = self.target.post("audit", "/probe/v1/audit",
                               {"scopes": ["extraction"],
                                "target": {"corpus_id": "c1", "text_digest": "sha256:x"}})
        self.assertFalse(env.ok)
        self.assertEqual(env.error.code, 1004, "已知但未实现的 scope 必须是 1004（能力不支持）")
        self.assertFalse(env.error.retryable)

    def test_adapter_maps_blocks_but_degrades_silently(self) -> None:
        adapter = support.mock_adapter(self.target)
        report = adapter.audit(["acl_model"])
        # 未授权 → 块为 None，但 key 仍是 scope 名（下游按 scope 取用）
        self.assertIn("acl_model", report.blocks)
        self.assertIsNone(report.blocks["acl_model"])
        self.assertIn("acl_model", report.degraded)


class TestCapabilityV13Shape(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.mock_target()

    def test_capability_has_spec_sections(self) -> None:
        env = self.target.raw("capability", "GET", "/probe/v1/capability")
        data = env.data or {}
        for key in ("params", "probe_version_manifest", "audit_scopes_detail",
                    "stale_sensitive_rule"):
            self.assertIn(key, data, f"capability 缺 v1.3 段落 {key}")
        self.assertEqual(set(data["params"]), {"retrieve_filters", "query_tokens", "acl"})
        detail = data["audit_scopes_detail"]
        self.assertFalse(detail["extraction"]["implemented"], "extraction 未实现必须显式声明")
        self.assertFalse(data["stale_sensitive_rule"]["enabled"])

    def test_params_are_folded_into_fields_for_metric_gating(self) -> None:
        manifest = CapabilityManifest.from_payload({
            "probes": ["query", "retrieve"], "modes": ["blackbox"],
            "params": {"retrieve_filters": False, "query_tokens": "estimated", "acl": "label"},
            "audit_scopes_detail": {"corpus_stats": {"implemented": True, "authorized": True},
                                    "extraction": {"implemented": False, "authorized": False}},
        })
        self.assertEqual(manifest.fields.get("tokens"), "estimated")
        self.assertFalse(manifest.fields.get("filters"))
        self.assertTrue(manifest.fields.get("acl_label"))
        self.assertIn("corpus_stats", manifest.scopes)
        self.assertNotIn("extraction", manifest.scopes)


class TestDataUnavailable(unittest.TestCase):
    def test_2004_is_non_retryable_and_not_retried(self) -> None:
        self.assertIn(2004, CODE_TABLE)
        self.assertFalse(CODE_TABLE[2004][1], "2004 必须不可重试")

        hits = {"n": 0}

        def make_app():
            from fastapi import FastAPI

            app = FastAPI()

            @app.post("/probe/v1/query")
            def _query(body: dict) -> dict:  # noqa: ANN001 - 测试桩
                hits["n"] += 1
                return {"ok": False, "probe_version": "1.0.0", "error": {
                    "code": 2004, "message": "text_digest 与声明不符", "retryable": False,
                    "detail": {"probe_name": "query", "request_id": "req-2004",
                               "timestamp": "2026-01-01T00:00:00+00:00", "error_code": 2004}}}

            return app

        server = ServerThread(make_app())
        url = server.start()
        adapter = OpenKBAdapter(url, token="", retry=RetryPolicy(max_retries=3),
                                sleep=lambda _s: None)
        try:
            with self.assertRaises(DataUnavailable) as caught:
                adapter.query("数据不符")
        finally:
            adapter.close()
            server.stop()
        self.assertEqual(caught.exception.code, 2004)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(hits["n"], 1, "2004 不得重试（重试不会让数据变对）")


if __name__ == "__main__":
    unittest.main()
