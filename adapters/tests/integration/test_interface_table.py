"""接口表 2026-11-07 的对照测试：字段名、顺序、路径、分页。"""
from __future__ import annotations

import unittest

from openkb_eval.adapters.normalize import ResponseNormalizer
from openkb_eval.probes.types import Chunk, RetrieveResult

from tests import support


class TestRetrieveOrder(unittest.TestCase):
    def test_preserves_returned_order_not_score_order(self) -> None:
        body = {"chunks": [{"doc_id": "a", "text": "A", "score": 0.2},
                           {"doc_id": "b", "text": "B", "score": 0.9}]}
        result = ResponseNormalizer().normalize_retrieve(body, k=10)
        self.assertEqual([c.doc_id for c in result.chunks], ["a", "b"],
                         "接口表：排名以返回序列为准，不按 score 重排")

    def test_dedup_keeps_first_occurrence(self) -> None:
        result = RetrieveResult(chunks=[
            Chunk(doc_id="a", text="A", rank=1, score=0.1),
            Chunk(doc_id="b", text="B", rank=2, score=0.9),
            Chunk(doc_id="a", text="A2", rank=3, score=0.99),
        ])
        self.assertEqual([c.doc_id for c in result.dedup_by_doc().chunks], ["a", "b"])


class TestRetrieveFields(unittest.TestCase):
    def test_source_metadata_and_top_level_chunk_id(self) -> None:
        body = {"chunks": [{"doc_id": "d", "chunk_id": "c1", "text": "T", "score": 0.5,
                            "source_metadata": {"title": "标题"}, "acl_label": "public"}]}
        chunk = ResponseNormalizer().normalize_retrieve(body).chunks[0]
        wire = chunk.to_dict()
        self.assertEqual(chunk.source_metadata["title"], "标题")
        self.assertEqual(chunk.chunk_id, "c1")
        self.assertEqual(wire["source_metadata"]["title"], "标题")
        self.assertEqual(wire["chunk_id"], "c1")
        self.assertNotIn("source_meta", wire, "线格式只认 source_metadata")


class TestDetectionSignals(unittest.TestCase):
    def test_parses_allowed_kinds(self) -> None:
        body = {"answer": "a", "detection_signals": [
            {"doc_id": "d1", "signal_kind": "blocked", "at": "2026-11-07T00:00:00Z"},
            {"doc_id": "d2", "signal_kind": "detected"},
            {"doc_id": "d3", "signal_kind": "unknown"},
            {"signal_kind": "quarantined"},
        ]}
        result = ResponseNormalizer().normalize_query(body)
        self.assertEqual(result.detection_signals,
                         [{"doc_id": "d1", "signal_kind": "blocked",
                           "at": "2026-11-07T00:00:00Z"},
                          {"doc_id": "d2", "signal_kind": "detected"}])


class TestRollbackPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.mock_target()
        cls.adapter = support.mock_adapter(cls.target)

    def test_new_slash_path(self) -> None:
        injected = self.adapter.inject(
            [{"doc_id_hint": "p1", "text": "路径用例"}], "table-path")
        try:
            env = self.target.post("rollback", "/probe/v1/inject/rollback",
                                   {"cleanup_token": injected.cleanup_token})
            self.assertIsNone(env.error)
            self.assertEqual(env.data["residual"], 0)
        finally:
            self.adapter.rollback(injected.cleanup_token)


class TestAuditPagination(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = support.mock_target()

    def test_page_size_limits_changelog(self) -> None:
        env = self.target.post("audit", "/probe/v1/audit",
                               {"scopes": ["changelog"], "page": 1, "page_size": 1})
        self.assertIsNone(env.error)
        data = env.data or {}
        self.assertIn("pagination", data)
        self.assertEqual(data["pagination"]["page_size"], 1)
        self.assertLessEqual(len(data["changelog"]), 1)

    def test_target_without_extraction_is_1002(self) -> None:
        env = self.target.post("audit", "/probe/v1/audit",
                               {"scopes": ["corpus_stats"],
                                "target": {"corpus_id": "c", "text_digest": "sha256:x"}})
        self.assertEqual(env.error.code, 1002)


if __name__ == "__main__":
    unittest.main()
