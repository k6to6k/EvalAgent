"""探针出口契约：定长字段、分数尺度、docs/chunks 双视图。

这三条是"探针层后面固定下来"的具体含义——换平台时它们不许变。
"""
from __future__ import annotations

import unittest

from openkb_eval.metric_driver.legacy_inputs import build_rows, chunk_rank
from openkb_eval.probes.types import Chunk, RetrieveResult


class TestChunkMetricDict(unittest.TestCase):
    def test_missing_chunk_id_is_explicit_none(self) -> None:
        """归档格式缺键（看得出"没给"），计算格式必须给 null。"""
        chunk = Chunk(doc_id="d1", text="正文", score=0.5, rank=1)
        self.assertNotIn("chunk_id", chunk.to_dict())
        metric = chunk.to_metric_dict()
        self.assertEqual(set(metric), {"doc_id", "chunk_id", "text", "score",
                                      "rank", "source_metadata"})
        self.assertIsNone(metric["chunk_id"])

    def test_present_chunk_id_kept(self) -> None:
        chunk = Chunk(doc_id="d1", text="正文", chunk_id="c1", rank=2)
        self.assertEqual(chunk.to_metric_dict()["chunk_id"], "c1")


class TestScoreScale(unittest.TestCase):
    CFG = {"chunk_paths": ["results"], "id_keys": ["doc_id"], "chunk_id_keys": ["chunk_id"],
           "text_keys": ["text"], "score_keys": ["score"]}

    def _run(self, scores, *, scale="auto"):
        from openkb_eval.adapters.normalize import MappingSpec, ResponseNormalizer

        cfg = {**self.CFG, "score_scale": scale}
        normalizer = ResponseNormalizer(MappingSpec.from_config(cfg))
        body = {"results": [{"doc_id": f"d{i}", "chunk_id": f"c{i}", "text": "t", "score": s}
                            for i, s in enumerate(scores)]}
        return normalizer.normalize_retrieve(body, k=10)

    def test_cosine_scale_detected(self) -> None:
        self.assertEqual(self._run([0.9, 0.7]).score_scale, "0-1")

    def test_percent_scale_detected_but_not_rescaled(self) -> None:
        """auto 只标注不换算：BM25 的 12.5 不该被当成 12.5%。"""
        result = self._run([88.0, 12.5])
        self.assertEqual(result.score_scale, "0-100")
        self.assertEqual([c.score for c in result.chunks], [88.0, 12.5])

    def test_declared_percent_is_rescaled(self) -> None:
        result = self._run([88.0, 12.5], scale="0-100")
        self.assertEqual(result.score_scale, "0-1(declared-100)")
        self.assertEqual([c.score for c in result.chunks], [0.88, 0.125])

    def test_unscored_has_empty_scale(self) -> None:
        result = self._run([None, None])
        self.assertEqual(result.score_scale, "")


class TestDualViews(unittest.TestCase):
    ITEMS = [{"qid": "q1", "question": "问", "gold_chunk_ids": ["d1_c0"], "answerable": True,
              "domain": "same", "hops": 1}]

    def _retrieve(self, item, k):
        return [
            {"doc_id": "d1", "chunk_id": "d1_c0", "rank": 1, "score": 0.9},
            {"doc_id": "d1", "chunk_id": "d1_c1", "rank": 2, "score": 0.8},
            {"doc_id": "d2", "chunk_id": "d2_c0", "rank": 3, "score": 0.7},
        ]

    def test_docs_and_chunks_both_present(self) -> None:
        rows = build_rows(self.ITEMS, self._retrieve, None,
                          lambda cid: str(cid).rsplit("_c", 1)[0])
        row = rows[0]
        self.assertEqual(row["docs"], ["d1", "d2"], "文档级去重，同文档只留首个名次")
        self.assertEqual(row["chunks"], ["d1_c0", "d1_c1", "d2_c0"], "块级保留全部")
        self.assertEqual(row["gold_docs"], {"d1"})
        self.assertEqual(row["gold_chunks"], {"d1_c0"})

    def test_chunk_rank_skips_missing_ids(self) -> None:
        self.assertEqual(chunk_rank([{"chunk_id": "", "rank": 1},
                                     {"chunk_id": "c2", "rank": 2}], 5), ["c2"])

    def test_head_keeps_scale(self) -> None:
        result = RetrieveResult(chunks=[Chunk(doc_id="d", text="t", score=0.5, rank=1)],
                                score_scale="0-1")
        self.assertEqual(result.head(1).score_scale, "0-1")
        self.assertEqual(result.dedup_by_doc().score_scale, "0-1")


if __name__ == "__main__":
    unittest.main()
