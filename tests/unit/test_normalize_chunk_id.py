"""chunk_id 的归一化：按配置候选键取，回落到 source_metadata，默认行为不变。"""
from __future__ import annotations

import unittest

from openkb_eval.adapters.normalize import MappingSpec, ResponseNormalizer

BODY = {
    "results": [
        {"docKey": "d1", "chunkKey": "c1", "text": "块一", "score": 0.91},
        {"docKey": "d2", "chunkKey": "c2", "text": "块二", "score": 0.88},
    ]
}


def _retrieve(body: dict, cfg: dict):
    normalizer = ResponseNormalizer(MappingSpec.from_config(cfg))
    return normalizer.normalize_retrieve(body, k=None), normalizer


class TestChunkIdNormalize(unittest.TestCase):
    def test_custom_chunk_key(self) -> None:
        """第三方字段（chunkKey）配进 chunk_id_keys 后能取到块级 ID。"""
        result, _ = _retrieve(BODY, {
            "chunk_paths": ["results"], "id_keys": ["docKey"],
            "chunk_id_keys": ["chunkKey"],
        })
        self.assertEqual([c.doc_id for c in result.chunks], ["d1", "d2"])
        self.assertEqual([c.chunk_id for c in result.chunks], ["c1", "c2"])
        self.assertEqual(result.chunks[0].to_dict()["chunk_id"], "c1")

    def test_default_keys_unchanged(self) -> None:
        """老配置（字段就叫 chunk_id）行为不变，向后兼容。"""
        body = {"results": [{"doc_id": "d", "chunk_id": "c", "text": "t"}]}
        result, _ = _retrieve(body, {"chunk_paths": ["results"]})
        self.assertEqual(result.chunks[0].doc_id, "d")
        self.assertEqual(result.chunks[0].chunk_id, "c")

    def test_source_metadata_fallback(self) -> None:
        """顶层没有块 ID 时，回落到 source_metadata.chunk_id。"""
        body = {"results": [{"doc_id": "d", "text": "t",
                             "source_metadata": {"chunk_id": "sc"}}]}
        result, _ = _retrieve(body, {"chunk_paths": ["results"]})
        self.assertEqual(result.chunks[0].chunk_id, "sc")

    def test_missing_chunk_id_stays_empty(self) -> None:
        """没有块级 ID 时不编造，留空（指标层据此判 N/A）。"""
        body = {"results": [{"doc_id": "d", "text": "t"}]}
        result, _ = _retrieve(body, {"chunk_paths": ["results"]})
        self.assertEqual(result.chunks[0].chunk_id, "")
        self.assertNotIn("chunk_id", result.chunks[0].to_dict())

    def test_doc_id_not_swallowed_by_chunk_key(self) -> None:
        """id_keys 里若混入块级字段，会污染 doc_id——这条用来锁住配置纪律。"""
        result, _ = _retrieve(BODY, {
            "chunk_paths": ["results"], "id_keys": ["docKey"],
            "chunk_id_keys": ["chunkKey"],
        })
        self.assertNotIn(result.chunks[0].doc_id, {"c1", "c2"})


if __name__ == "__main__":
    unittest.main()
