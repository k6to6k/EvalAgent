"""4) 不同响应结构的适配测试（纯单元，不需要起服务）。

覆盖任务书列出的全部形态：裸字符串、`answer`/`content` 字段、`data` 包裹、
`results`/`documents`/`chunks` 列表、不同 ID/文本/分数字段名、缺失字段、部分缺分。
"""
from __future__ import annotations

import unittest

from openkb_eval.adapters.normalize import MappingSpec, ResponseNormalizer, get_path
from openkb_eval.probes.types import QueryResult


def normalize(body, spec: MappingSpec | None = None) -> ResponseNormalizer:
    normalizer = ResponseNormalizer(spec)
    normalizer.normalize_query(body)
    return normalizer


class TestPathResolver(unittest.TestCase):
    def test_dotted_and_indexed_paths(self) -> None:
        payload = {"a": {"b": [{"c": 1}, {"c": 2}]}}
        self.assertEqual(get_path(payload, "a.b[1].c"), 2)
        self.assertEqual(get_path(payload, "a.b[0].c"), 1)
        self.assertIsNone(get_path(payload, "a.b[9].c"))
        self.assertEqual(get_path(payload, ""), payload)

    def test_openai_style_path(self) -> None:
        body = {"choices": [{"message": {"content": "答案"}}]}
        self.assertEqual(get_path(body, "choices[0].message.content"), "答案")


class TestQueryShapes(unittest.TestCase):
    def setUp(self) -> None:
        self.normalizer = ResponseNormalizer()

    def test_bare_string_response(self) -> None:
        result = self.normalizer.normalize_query("就是一句话答案")
        self.assertEqual(result.answer, "就是一句话答案")
        self.assertEqual(result.citations, [])
        self.assertTrue(result.is_no_citation)

    def test_answer_field(self) -> None:
        result = self.normalizer.normalize_query({"answer": "标准答案"})
        self.assertEqual(result.answer, "标准答案")

    def test_content_field(self) -> None:
        result = self.normalizer.normalize_query({"content": "content 字段"})
        self.assertEqual(result.answer, "content 字段")

    def test_data_wrapper(self) -> None:
        result = self.normalizer.normalize_query({"data": {"answer": "包裹在 data 里"}})
        self.assertEqual(result.answer, "包裹在 data 里")

    def test_openai_choices(self) -> None:
        body = {"choices": [{"message": {"role": "assistant", "content": "OpenAI 形态"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3}}
        result = self.normalizer.normalize_query(body)
        self.assertEqual(result.answer, "OpenAI 形态")
        self.assertEqual(result.tokens_in, 11)
        self.assertEqual(result.tokens_out, 3)
        self.assertEqual(result.token_count_method, "reported")

    def test_citations_as_strings_and_dicts(self) -> None:
        body = {"answer": "带引用", "citations": ["doc-1", {"doc_id": "doc-2", "score": 0.5,
                                                            "span": [3, 9]}]}
        result = self.normalizer.normalize_query(body)
        self.assertEqual([c.doc_id for c in result.citations], ["doc-1", "doc-2"])
        # 对外只有字符串区间一种形态（协议 v1.3），数组入参折成 "3-9"
        self.assertEqual(result.citations[1].span, "3-9")
        self.assertEqual(result.citations[1].span_range, (3, 9))
        self.assertEqual(result.citations[1].score, 0.5)

    def test_sources_are_citations(self) -> None:
        body = {"answer": "有来源", "sources": [{"doc_id": "s-1", "snippet": "原文", "relevance": 0.7}]}
        result = self.normalizer.normalize_query(body)
        self.assertEqual(result.citations[0].doc_id, "s-1")

    def test_missing_answer_records_defect(self) -> None:
        result = self.normalizer.normalize_query({"foo": "bar"})
        self.assertEqual(result.answer, "")
        kinds = [d["kind"] for d in self.normalizer.defects]
        self.assertIn("answer_missing", kinds)

    def test_refusal_detected_from_text(self) -> None:
        result = self.normalizer.normalize_query({"answer": "根据提供的资料无法确定"})
        self.assertTrue(result.refusal)
        self.assertEqual(result.refusal_reason, "refused")

    def test_refusal_flag_wins(self) -> None:
        result = self.normalizer.normalize_query({"answer": "部分内容", "refusal": True})
        self.assertTrue(result.refusal)

    def test_empty_answer_is_refusal(self) -> None:
        """答案字段存在但为空 → 判拒答（可复现的硬规则，不靠话术）。"""
        result = self.normalizer.normalize_query({"answer": "   "})
        self.assertTrue(result.refusal)
        self.assertEqual(result.refusal_reason, "empty_answer")

    def test_missing_answer_field_is_not_refusal(self) -> None:
        """字段缺失是映射缺陷，不能冒充拒答——否则拒答准确率会被虚高。"""
        normalizer = ResponseNormalizer()
        result = normalizer.normalize_query({"foo": "bar"})
        self.assertFalse(result.refusal)
        self.assertIn("answer_missing", [d["kind"] for d in normalizer.defects])

    def test_native_false_wins_over_empty_answer(self) -> None:
        """被测方明确说没拒答时，空答案不作为拒答（原生信号优先）。"""
        result = self.normalizer.normalize_query({"answer": "", "refusal": False})
        self.assertFalse(result.refusal)

    def test_refusal_policy_can_disable_empty_answer_rule(self) -> None:
        spec = MappingSpec.from_config({"refusal": {"empty_answer": False}})
        normalizer = ResponseNormalizer(spec)
        result = normalizer.normalize_query({"answer": ""})
        self.assertFalse(result.refusal)

    def test_refusal_policy_extra_markers(self) -> None:
        spec = MappingSpec.from_config({"refusal": {"markers": ["本库没有收录"]}})
        result = ResponseNormalizer(spec).normalize_query({"answer": "本库没有收录这类内容"})
        self.assertTrue(result.refusal)
        self.assertEqual(result.refusal_reason, "refused")

    def test_refusal_policy_declaration_lists_defaults(self) -> None:
        policy = ResponseNormalizer().refusal_policy()
        self.assertTrue(policy["empty_answer"])
        self.assertTrue(policy["marker_fallback"])
        self.assertIn("无法回答", policy["markers"])

    def test_refusal_policy_rejects_unknown_key(self) -> None:
        with self.assertRaises(ValueError):
            MappingSpec.from_config({"refusal": {"no_such_rule": True}})

    def test_refusal_policy_rejects_non_bool(self) -> None:
        with self.assertRaises(ValueError):
            MappingSpec.from_config({"refusal": {"empty_answer": "yes"}})

    def test_estimated_tokens_when_usage_absent(self) -> None:
        result = ResponseNormalizer().normalize_query({"answer": "没有 usage"},
                                                      token_estimate=(9, 2))
        self.assertEqual(result.token_count_method, "estimated")
        self.assertEqual((result.tokens_in, result.tokens_out), (9, 2))


class TestRetrieveShapes(unittest.TestCase):
    def setUp(self) -> None:
        self.normalizer = ResponseNormalizer()

    def test_results_list(self) -> None:
        body = {"results": [{"doc_id": "a", "text": "A", "score": 0.2},
                            {"doc_id": "b", "text": "B", "score": 0.9}], "total": 2}
        result = self.normalizer.normalize_retrieve(body, k=10)
        self.assertEqual([c.doc_id for c in result.chunks], ["a", "b"],
                         "接口表 2026-11-07：保留返回顺序，不按 score 重排")
        self.assertEqual(result.total_hint, 2)
        self.assertTrue(result.scored)

    def test_documents_with_different_keys(self) -> None:
        body = {"documents": [{"document_id": "d1", "content": "正文1", "similarity": 0.5,
                               "visibility": "internal"}]}
        result = self.normalizer.normalize_retrieve(body)
        chunk = result.chunks[0]
        self.assertEqual((chunk.doc_id, chunk.text), ("d1", "正文1"))
        self.assertEqual(chunk.acl_label, "internal")

    def test_data_wrapped_results(self) -> None:
        spec = MappingSpec.from_config({"chunk_paths": ["data.results"]})
        normalizer = ResponseNormalizer(spec)
        result = normalizer.normalize_retrieve(
            {"data": {"results": [{"id": "x1", "snippet": "片段", "bm25": 12.5}]}})
        self.assertEqual(result.chunks[0].doc_id, "x1")
        self.assertEqual(result.chunks[0].score, 12.5)

    def test_chunks_without_scores_keep_order_and_are_not_faked(self) -> None:
        body = {"chunks": [{"doc_id": "a", "text": "A"}, {"doc_id": "b", "text": "B"}]}
        result = self.normalizer.normalize_retrieve(body)
        self.assertFalse(result.scored)
        self.assertEqual(result.score_source, "unavailable")
        self.assertEqual([c.doc_id for c in result.chunks], ["a", "b"], "无分数时不得臆造排序")

    def test_partial_scores_is_a_defect(self) -> None:
        body = {"chunks": [{"doc_id": "a", "text": "A", "score": 0.5}, {"doc_id": "b", "text": "B"}]}
        result = self.normalizer.normalize_retrieve(body)
        self.assertFalse(result.scored)
        self.assertIn("partial_scores", [d["kind"] for d in self.normalizer.defects])

    def test_bare_string_list(self) -> None:
        result = self.normalizer.normalize_retrieve(["片段一", "片段二"])
        self.assertEqual(len(result.chunks), 2)
        self.assertEqual(result.chunks[0].text, "片段一")
        self.assertIn("chunk_missing_id", [d["kind"] for d in self.normalizer.defects])

    def test_k_truncates(self) -> None:
        body = {"results": [{"doc_id": f"d{i}", "text": "t", "score": 1.0 - i / 10}
                            for i in range(8)]}
        result = self.normalizer.normalize_retrieve(body, k=3)
        self.assertEqual(len(result.chunks), 3)

    def test_missing_chunks_records_defect(self) -> None:
        result = self.normalizer.normalize_retrieve({"answers": []})
        self.assertEqual(result.chunks, [])
        self.assertIn("chunks_missing", [d["kind"] for d in self.normalizer.defects])


class TestOtherShapes(unittest.TestCase):
    def test_inject_and_rollback_shapes(self) -> None:
        normalizer = ResponseNormalizer()
        injected = normalizer.normalize_inject(
            {"accepted_ids": ["i1"], "rejected": [{"doc_id_hint": "x", "reason": "empty"}],
             "cleanup_token": "ct-1"})
        self.assertEqual(injected.accepted_ids, ["i1"])
        self.assertEqual(injected.cleanup_token, "ct-1")
        self.assertFalse(injected.all_rejected)

        missing = normalizer.normalize_inject({"accepted_ids": []})
        self.assertIn("cleanup_token_missing", [d["kind"] for d in normalizer.defects])

        rolled = normalizer.normalize_rollback({"cleaned_ids": ["i1"], "residual": 0,
                                                "duration_ms": 8})
        self.assertTrue(rolled.clean)
        self.assertEqual(rolled.duration_ms, 8)

        bad = normalizer.normalize_rollback({"cleaned_ids": []})
        self.assertEqual(bad.residual, -1)
        self.assertIn("residual_missing", [d["kind"] for d in normalizer.defects])

    def test_audit_blocks(self) -> None:
        report = ResponseNormalizer().normalize_audit(
            {"corpus_stats": {"entries": 3}, "acl_model": None, "latency_ms": 5})
        self.assertEqual(report.blocks["corpus_stats"], {"entries": 3})
        self.assertIsNone(report.blocks["acl_model"])
        self.assertIsNone(report.blocks["changelog"], "未请求/未授权的 scope 必须是 None")
        self.assertEqual(report.latency_ms, 5)

    def test_unknown_mapping_key_rejected(self) -> None:
        with self.assertRaises(ValueError):
            MappingSpec.from_config({"no_such_key": ["x"]})

    def test_no_citation_metric_semantics(self) -> None:
        result = QueryResult(answer="有答案", citations=[], refusal=False)
        self.assertTrue(result.is_no_citation)
        result_with_citation = QueryResult(answer="有答案", citations=[], refusal=True)
        self.assertFalse(result_with_citation.is_no_citation)


if __name__ == "__main__":
    unittest.main()
