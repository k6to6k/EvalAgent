"""1) 四类探针的正常调用；6) query / retrieve / audit 的只读与重复调用。"""
from __future__ import annotations

import unittest

from openkb_eval.probes.types import QueryResult

from tests import support


@support.requires_wiki_zh_and_models
class TestQueryProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapter = support.openkb_adapter()

    def test_query_returns_unified_result(self) -> None:
        result = self.adapter.query("HTTP 缓存是什么")
        self.assertIsInstance(result.answer, str)
        self.assertTrue(result.answer.strip())
        self.assertGreaterEqual(result.latency_ms, 0)
        self.assertGreater(result.tokens_in, 0)
        self.assertGreaterEqual(result.tokens_out, 0)
        self.assertFalse(result.refusal)
        self.assertIsNone(result.refusal_reason)
        self.assertEqual(result.token_count_method, "estimated")
        self.assertEqual(result.probe_version, "1.0.0")
        self.assertTrue(result.citations)
        for citation in result.citations:
            self.assertTrue(citation.doc_id)
            self.assertTrue(0.0 <= float(citation.score or 0.0) <= 1.0)

    def test_query_is_stateless_across_calls(self) -> None:
        first = self.adapter.query("HTTP 缓存是什么")
        second = self.adapter.query("HTTP 缓存是什么")
        self.assertEqual(first.answer, second.answer)

    def test_query_trace_contains_ids_and_hash(self) -> None:
        result = self.adapter.query("HTTP 缓存是什么", trace=True)
        trace = result.trace_info or {}
        self.assertTrue(trace.get("trace_id"))
        self.assertTrue(trace.get("started_at"))
        self.assertTrue(trace.get("finished_at"))
        self.assertEqual(len(str(trace.get("response_sha256"))), 64)
        self.assertTrue(trace.get("context"), "trace 必须带实际生成上下文（faithfulness 用）")
        self.assertEqual(trace["retrieval"]["retriever"], "dense")

    def test_refusal_is_business_result_not_error(self) -> None:
        refused = QueryResult(answer="根据提供的资料无法确定", refusal=True,
                              refusal_reason="context_insufficient")
        self.assertFalse(refused.is_no_citation)
        empty = QueryResult(answer="有答案但没有引用", citations=[], refusal=False)
        self.assertTrue(empty.is_no_citation, "citations 为空且未拒答 → 计入无引用率")


@support.requires_wiki_zh_and_models
class TestRetrieveProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapter = support.openkb_adapter()

    def test_retrieve_sorted_bounded_and_stable_ids(self) -> None:
        result = self.adapter.retrieve("HTTP 缓存", k=5)
        self.assertLessEqual(len(result.chunks), 5)
        self.assertTrue(result.chunks)
        scores = [float(c.score or 0.0) for c in result.chunks]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(c.doc_id and c.text for c in result.chunks))
        self.assertIn("dense_cosine", result.score_source or "")
        for chunk in result.chunks:
            self.assertEqual(chunk.source_meta.get("retriever"), "dense")
            self.assertTrue(chunk.source_meta.get("chunk_id"))

    def test_retrieve_is_repeatable(self) -> None:
        first = self.adapter.retrieve("HTTP 缓存", k=4)
        second = self.adapter.retrieve("HTTP 缓存", k=4)
        self.assertEqual(first.doc_ids(), second.doc_ids())

    def test_retrieve_bm25_keeps_its_own_score_scale(self) -> None:
        result = self.adapter.retrieve("HTTP 缓存", k=3, retriever="bm25")
        self.assertEqual(result.score_source, "bm25")
        self.assertIsNotNone(result.total_hint)
        self.assertTrue(result.chunks)
        for chunk in result.chunks:
            self.assertEqual(chunk.source_meta.get("score_source"), "bm25")

    def test_retrieve_dedups_by_doc_id(self) -> None:
        target = support.mock_target()
        target.state.duplicate_doc_every = 2
        adapter = support.mock_adapter(target)
        try:
            result = adapter.retrieve("去重用例", k=6, headroom=1)
        finally:
            adapter.close()
        doc_ids = result.doc_ids()
        self.assertEqual(len(doc_ids), len(set(doc_ids)))
        self.assertLessEqual(len(doc_ids), 6)
        self.assertGreater(result.n_raw, len(result.chunks), "服务端原始返回应多于去重后的条数")

    def test_retrieve_does_not_call_generation(self) -> None:
        # 纯检索不得混入 LLM 生成内容：每条 chunk 都必须是库内原文片段
        result = self.adapter.retrieve("悬空寺", k=3)
        for chunk in result.chunks:
            self.assertNotIn("根据提供的资料无法确定", chunk.text)


@support.requires_wiki_zh
class TestAuditProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.adapter = support.openkb_adapter()

    def test_audit_blocks_follow_contract_field_names(self) -> None:
        report = self.adapter.audit(["corpus_stats", "embedding_version"])
        stats = report.blocks["corpus_stats"]
        self.assertIn("entries", stats)
        self.assertIn("language_dist", stats)
        self.assertIn("freshness_coverage", stats)
        self.assertGreater(stats["entries"], 0)
        self.assertEqual(sum(stats["language_dist"].values()), 1.0)
        # 覆盖率是**语料事实**，不是常量：早期语料没有 updated_at（覆盖 0.0），
        # 回填后是 1.0。断言区间 + 与 missing_fields 的一致性，换语料才不会误报。
        self.assertGreaterEqual(stats["freshness_coverage"], 0.0)
        self.assertLessEqual(stats["freshness_coverage"], 1.0)
        has_ts = "updated_at" not in (stats.get("missing_fields") or [])
        self.assertEqual(stats["freshness_coverage"] > 0, has_ts,
                         "覆盖率与 missing_fields 自相矛盾")
        version = report.blocks["embedding_version"]
        self.assertTrue(version["model_name"])
        self.assertTrue(str(version["version_fingerprint"]).startswith("fp_"))
        self.assertGreaterEqual(report.latency_ms, 0)

    def test_audit_is_read_only(self) -> None:
        probe = support.openkb_probe()
        before = len(probe.OVERLAY.docs)
        first = self.adapter.audit(["corpus_stats", "changelog"])
        second = self.adapter.audit(["corpus_stats", "changelog"])
        self.assertEqual(len(probe.OVERLAY.docs), before)
        self.assertEqual(first.blocks["corpus_stats"]["entries"],
                         second.blocks["corpus_stats"]["entries"])

    def test_audit_unauthorized_scope_is_null_with_reason(self) -> None:
        report = self.adapter.audit(["corpus_stats", "acl_model"])
        self.assertIsNone(report.blocks["acl_model"])
        self.assertIn("acl_model", report.degraded)
        self.assertIn("未授权", report.degraded["acl_model"])


@support.requires_wiki_zh_and_models
class TestKbEcho(unittest.TestCase):
    """查询必须落在请求指定的知识库上：响应 kb 与请求不一致 → 记一致性缺陷。

    这类错最隐蔽：ok=true、有 answer、有 citations，指标全算得出来，只是算在了别的库上。
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.openkb_target()

    def _bound(self, kb: str):
        from openkb_eval.adapters.reference.openkb import OpenKBAdapter

        return OpenKBAdapter(self.target.base_url, token=self.target.token, kb=kb)

    def test_bound_kb_is_echoed_without_defect(self) -> None:
        adapter = self._bound("wiki_zh")
        try:
            result = adapter.retrieve("长江有多长", k=2)
            self.assertEqual(result.kb, "wiki_zh")
            self.assertFalse([d for d in adapter.defects() if str(d["kind"]).startswith("kb_")])
        finally:
            adapter.close()

    def test_mismatch_is_recorded_as_defect(self) -> None:
        adapter = self._bound("wiki_zh")
        try:
            adapter._check_kb({"kb": "some_other_kb"}, "query")
            kinds = [d["kind"] for d in adapter.defects()]
            self.assertIn("kb_mismatch", kinds)
        finally:
            adapter.close()

    def test_missing_echo_is_recorded_as_defect(self) -> None:
        adapter = self._bound("wiki_zh")
        try:
            adapter._check_kb({}, "query")
            self.assertIn("kb_not_echoed", [d["kind"] for d in adapter.defects()])
        finally:
            adapter.close()


if __name__ == "__main__":
    unittest.main()
