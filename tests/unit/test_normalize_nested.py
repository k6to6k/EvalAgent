"""嵌套结构的归一化：Dify / RAGFlow / MaxKB 的真实响应形状。

这些平台的检索结果不是平铺的：
  Dify     record.segment.content / record.segment.id
  RAGFlow  chunk.content / chunk.id / chunk.document_id
  MaxKB    paragraph.content / paragraph.id

原来只读第一层，接进来会是空结果。这里锁住行为。
"""
from __future__ import annotations

import unittest

from openkb_eval.adapters.normalize import MappingSpec, ResponseNormalizer


def normalize(body: dict, cfg: dict):
    n = ResponseNormalizer(MappingSpec.from_config(cfg))
    return n.normalize_retrieve(body, k=None), n


class TestDifyShape(unittest.TestCase):
    """Dify: POST /v1/datasets/{id}/retrieve → {records: [{score, segment: {...}}]}"""

    CFG = {
        "chunk_paths": ["records"],
        "id_keys": ["segment.document_id", "document_id"],
        "chunk_id_keys": ["segment.id", "id"],
        "text_keys": ["segment.content", "content"],
        "score_keys": ["score", "segment.keyword_score"],
        "title_keys": ["segment.document.name"],
    }
    BODY = {
        "query": {"content": "退休金怎么算"},
        "records": [
            {"score": 0.92, "segment": {"id": "seg-1", "document_id": "doc-1",
                                        "content": "退休金按缴费年限计算。",
                                        "document": {"name": "社保手册"}}},
            {"score": 0.71, "segment": {"id": "seg-2", "document_id": "doc-2",
                                        "content": "缴费满 15 年可领取。"}},
        ],
    }

    def test_fields(self) -> None:
        r, _ = normalize(self.BODY, self.CFG)
        self.assertEqual(len(r.chunks), 2)
        c0 = r.chunks[0]
        self.assertEqual(c0.doc_id, "doc-1")
        self.assertEqual(c0.chunk_id, "seg-1")
        self.assertEqual(c0.text, "退休金按缴费年限计算。")
        self.assertAlmostEqual(c0.score or 0, 0.92, places=3)
        self.assertEqual(c0.source_metadata.get("title"), "社保手册")

    def test_order_preserved(self) -> None:
        r, _ = normalize(self.BODY, self.CFG)
        self.assertEqual([c.rank for c in r.chunks], [1, 2])


class TestRagflowShape(unittest.TestCase):
    """RAGFlow: {chunks: [{id, document_id, content, similarity}]}"""

    CFG = {
        "chunk_paths": ["chunks"],
        "id_keys": ["document_id", "doc_id"],
        "chunk_id_keys": ["id"],
        "text_keys": ["content", "content_with_weight"],
        "score_keys": ["similarity", "score"],
    }
    BODY = {"chunks": [
        {"id": "c1", "document_id": "d1", "content": "第一条", "similarity": 0.88},
        {"id": "c2", "document_id": "d2", "content": "第二条", "similarity": 0.55},
    ]}

    def test_fields(self) -> None:
        r, _ = normalize(self.BODY, self.CFG)
        self.assertEqual(r.chunks[0].doc_id, "d1")
        self.assertEqual(r.chunks[0].chunk_id, "c1")
        self.assertEqual(r.chunks[0].text, "第一条")
        self.assertAlmostEqual(r.chunks[0].score or 0, 0.88, places=3)


class TestNestedDocIdFallback(unittest.TestCase):
    """嵌套优先、平铺兜底：同一份配置要能同时吃两种形状。"""

    CFG = {
        "chunk_paths": ["results"],
        "id_keys": ["segment.document_id", "docKey"],
        "chunk_id_keys": ["segment.id", "chunkKey"],
        "text_keys": ["segment.content", "text"],
    }

    def test_nested(self) -> None:
        body = {"results": [{"segment": {"id": "s", "document_id": "d", "content": "x"}}]}
        r, _ = normalize(body, self.CFG)
        self.assertEqual((r.chunks[0].doc_id, r.chunks[0].chunk_id), ("d", "s"))

    def test_flat(self) -> None:
        body = {"results": [{"docKey": "dk", "chunkKey": "ck", "text": "y"}]}
        r, _ = normalize(body, self.CFG)
        self.assertEqual((r.chunks[0].doc_id, r.chunks[0].chunk_id), ("dk", "ck"))
        self.assertEqual(r.chunks[0].text, "y")


class TestDegenerateScores(unittest.TestCase):
    """经济模式/纯关键词索引常见：分数全为 0，不能当成有效排序信号。

    Dify 的 economy 索引就返回 score=0.0。若当成 reported，nDCG/MRR 会拿全 0
    去算，输出一个看起来正常的假数。
    """

    CFG = {
        "chunk_paths": ["records"],
        "id_keys": ["segment.document_id"],
        "chunk_id_keys": ["segment.id"],
        "text_keys": ["segment.content"],
        "score_keys": ["score"],
    }

    def _body(self, scores):
        return {"records": [
            {"score": sc, "segment": {"id": f"s{i}", "document_id": f"d{i}", "content": f"t{i}"}}
            for i, sc in enumerate(scores)]}

    def test_all_zero_is_unavailable(self) -> None:
        r, n = normalize(self._body([0.0, 0.0, 0.0]), self.CFG)
        self.assertFalse(r.scored)
        self.assertEqual(r.score_source, "unavailable")
        self.assertTrue(all(c.score is None for c in r.chunks))
        self.assertEqual([x["kind"] for x in n.drain_defects()], ["degenerate_scores"])

    def test_distinct_scores_kept(self) -> None:
        r, n = normalize(self._body([0.9, 0.7, 0.5]), self.CFG)
        self.assertTrue(r.scored)
        self.assertEqual(r.score_source, "reported")
        self.assertEqual([c.score for c in r.chunks], [0.9, 0.7, 0.5])
        self.assertEqual(n.drain_defects(), [])

    def test_single_chunk_not_judged(self) -> None:
        """单条结果无法判断区分度，不许当退化处理。"""
        r, n = normalize(self._body([12.5]), self.CFG)
        self.assertTrue(r.scored)
        self.assertEqual(r.chunks[0].score, 12.5)
        self.assertEqual(n.drain_defects(), [])


if __name__ == "__main__":
    unittest.main()
