"""大库构建器（`openkb/buildbig.py`）的离线测试。

只测不花钱的部分：语料清洗、抽样去重、切块与写盘。编码用替身顶掉——
真实编码要加载 390MB 模型并跑 GPU，不该进单元测试。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from tests import support  # noqa: F401 - 复用 sys.path 设置
from openkb import buildbig, config, kbstore


def _write_parquet(path: Path, rows: list[dict]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


def _fake_vectors(texts: list[str], path: Path, *, model_dir=None, dtype="fp32",
                  batch=64, log=print) -> None:
    """替身：写一份形状正确、已归一化的假向量（每行都一样，检索结果无所谓）。"""
    vec = np.zeros((len(texts), 768), dtype=np.float32)
    vec[:, 0] = 1.0
    np.save(path, vec)


class StripTailTest(unittest.TestCase):
    def test_cuts_boilerplate_tail(self):
        body = "正文" * 120
        text = f"{body}\n参考文献\n[1] 某某书\n外部链接\n官网"
        out = buildbig.strip_tail(text)
        self.assertNotIn("参考文献", out)
        self.assertTrue(out.startswith(body))

    def test_keeps_short_text_as_is(self):
        text = "这是一条很短但有正文的条目。"
        self.assertEqual(buildbig.strip_tail(text), text)

    def test_short_body_before_marker_is_not_chopped(self):
        # 正文只有 10 字就撞上标记：切了会得到空语料，所以整段保留
        text = "短条目正文\n参考文献\n[1]"
        self.assertIn("参考文献", buildbig.strip_tail(text))


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.kb_dir = self.root / "kb"
        self.parquet = self.root / "wiki" / "train-00000-of-00001.parquet"
        long_a = "长江是中国第一长河，发源于青藏高原。"
        self.rows = [
            {"id": 1, "title": "长江", "url": "https://zh.wikipedia.org/wiki/长江",
             "text": (long_a + "它流经十一个省级行政区。") * 20 + "\n参考文献\n[1] 某资料"},
            {"id": 2, "title": "黄河", "url": "https://zh.wikipedia.org/wiki/黄河",
             "text": "黄河是中国第二长河，发源于巴颜喀拉山。" * 20},
            # 与 1 号内容前 400 字相同的重复条目，应被去重
            {"id": 3, "title": "长江(重复)", "url": "",
             "text": (long_a + "它流经十一个省级行政区。") * 20 + "\n参考文献\n[1] 某资料"},
            # 太短，应被 min_chars 挡掉
            {"id": 4, "title": "短条目", "url": "", "text": "太短了。"},
        ]
        _write_parquet(self.parquet, self.rows)

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_writes_docs_chunks_without_qa(self):
        with mock.patch.object(config, "KB_DIR", self.kb_dir), \
                mock.patch.object(buildbig, "encode_to_vectors", _fake_vectors), \
                mock.patch("openkb.kbstore.forget"):
            kb = buildbig.build("t_kb", wiki_paths=[self.parquet], target_chunks=10_000,
                                min_chars=100, log=lambda *_: None)

        self.assertEqual(kb.name, "t_kb")
        self.assertEqual(kb.meta["n_docs"], 2, "重复条目应被去重、短条目应被挡掉")
        self.assertFalse((self.kb_dir / "t_kb" / "qa.jsonl").exists(),
                         "这个库按设计不生成 qa.jsonl")
        self.assertEqual(len(kb.chunks), kb.meta["n_chunks"])
        self.assertEqual(kb.vectors.shape, (len(kb.chunks), 768))

        # 每块的 pos 必须真的是它在原文里的位置，否则引用区间会错
        docs = {d["doc_id"]: d["text"] for d in kb.docs}
        for chunk in kb.chunks:
            text = docs[chunk["doc_id"]]
            self.assertEqual(text[chunk["pos"]:chunk["pos"] + len(chunk["text"])],
                             chunk["text"], chunk["chunk_id"])

    def test_target_chunks_stops_the_scan(self):
        with mock.patch.object(config, "KB_DIR", self.kb_dir), \
                mock.patch.object(buildbig, "encode_to_vectors", _fake_vectors), \
                mock.patch("openkb.kbstore.forget"):
            kb = buildbig.build("t_small", wiki_paths=[self.parquet], target_chunks=2,
                                min_chars=100, log=lambda *_: None)
        self.assertGreaterEqual(len(kb.chunks), 2)
        self.assertEqual(kb.meta["n_docs"], 1, "到量即停，不该把第二篇也切进来")

    def test_existing_kb_is_not_overwritten(self):
        self.kb_dir.mkdir(parents=True)
        (self.kb_dir / "t_kb").mkdir()
        (self.kb_dir / "t_kb" / "meta.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(config, "KB_DIR", self.kb_dir):
            with self.assertRaises(FileExistsError):
                buildbig.build("t_kb", wiki_paths=[self.parquet], log=lambda *_: None)

    def test_meta_records_source_and_license(self):
        with mock.patch.object(config, "KB_DIR", self.kb_dir), \
                mock.patch.object(buildbig, "encode_to_vectors", _fake_vectors), \
                mock.patch("openkb.kbstore.forget"):
            buildbig.build("t_meta", wiki_paths=[self.parquet], target_chunks=10_000,
                           min_chars=100, log=lambda *_: None)
        meta = json.loads((self.kb_dir / "t_meta" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["origin"], "build_open_kb")
        self.assertEqual(meta["sources"][0]["license"], "CC BY-SA 4.0")
        self.assertEqual(meta["n_qa"], 0)


class ChunkOffsetTest(unittest.TestCase):
    """块的 pos 必须能直接切回原文——引用区间（span）就是这么回填的。"""

    def test_chunk_text_is_verbatim_slice(self):
        text = ("第一段第一句。\n\n第一段第二句。\n\n\n第二段第一句。\n\n"
                "第二段第二句，稍微长一些以便凑够一块。\n\n第三段。")
        chunks = kbstore.split_document(text, 20, 0)
        self.assertGreater(len(chunks), 1)
        for chunk, pos in chunks:
            self.assertEqual(text[pos:pos + len(chunk)], chunk, f"pos={pos} {chunk!r}")

    def test_consecutive_newlines_survive_inside_a_chunk(self):
        text = "甲。\n\n\n乙。丙丁戊己庚辛。"
        chunks = kbstore.split_document(text, 40, 0)
        joined = "".join(c for c, _ in chunks)
        self.assertIn("\n\n\n", joined, "连续换行不能被吞掉，否则块文本不是原文子串")


if __name__ == "__main__":
    unittest.main()
