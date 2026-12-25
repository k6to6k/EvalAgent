"""出题工具（openkb/qatool.py）：抽样的可复现性、校验能不能挡住错题。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb import kbstore, qatool

# 240 字左右、有完整句的中文段落，够 qatool.MIN_LEN
_PARA = (
    "长江发源于青藏高原的唐古拉山脉，干流全长约6300公里，"
    "流经青海、西藏、四川、云南、重庆、湖北、湖南、江西、安徽、江苏、上海十一个省级行政区，"
    "最后注入东海。"
) * 3


def _write_chunks(root: Path, n: int = 8) -> list[dict]:
    rows = [{
        "chunk_id": f"wiki_{1000 + i}_c000",
        "doc_id": f"wiki_{1000 + i}",
        "title": f"条目{i}",
        "text": _PARA,
        "pos": 0,
    } for i in range(n)]
    kbstore.write_jsonl(root / "chunks.jsonl", rows)
    return rows


def _write_qa(path: Path, rows: list[dict | str]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")


def _qa(**kw) -> dict:
    base = {
        "qid": "wz-0001",
        "question": "长江干流全长约多少公里？",
        "type": "number",
        "answerable": True,
        "reference_answer": "干流全长约6300公里",
        "gold_chunk_ids": ["wiki_1000_c000"],
    }
    base.update(kw)
    return base


class UsableTest(unittest.TestCase):
    def test_normal_paragraph_usable(self):
        self.assertTrue(qatool.is_usable(_PARA))

    def test_rejects_too_short(self):
        self.assertFalse(qatool.is_usable("长江很长。"))

    def test_rejects_latin_block(self):
        self.assertFalse(qatool.is_usable("The Yangtze is long. " * 30))

    def test_rejects_table_fragment(self):
        self.assertFalse(qatool.is_usable("| a | b | c | d | e | f |\n" * 20))

    def test_rejects_block_without_sentence(self):
        self.assertFalse(qatool.is_usable("长江" * 150))


class SampleTest(unittest.TestCase):
    def test_batches_and_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_chunks(root, n=25)
            st = qatool.sample(root / "chunks.jsonl", root / "out", n=20, per_batch=5)
            self.assertEqual(st["sampled"], 20)
            self.assertEqual(st["batches"], 4)
            files = sorted(p.name for p in (root / "out").glob("batch_*.txt"))
            self.assertEqual(files, [f"batch_{i:02d}.txt" for i in range(1, 5)])
            first = (root / "out" / "batch_01.txt").read_text(encoding="utf-8")
            self.assertIn("第 1 批 / 共 4 批", first)
            self.assertIn("wz-0001", first)
            self.assertIn("<<<CHUNK 1>>>", first)
            self.assertIn("wiki_", first)
            idx = (root / "out" / "index.tsv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(idx), 21)  # 表头 + 20 行

    def test_same_seed_same_pick(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_chunks(root, n=30)
            a = qatool.sample(root / "chunks.jsonl", root / "a", n=12, per_batch=4, seed=7)
            b = qatool.sample(root / "chunks.jsonl", root / "b", n=12, per_batch=4, seed=7)
            self.assertEqual(a["sampled"], b["sampled"])
            for name in ("batch_01.txt", "batch_02.txt", "batch_03.txt"):
                self.assertEqual((root / "a" / name).read_text(encoding="utf-8"),
                                 (root / "b" / name).read_text(encoding="utf-8"))

    def test_skips_answered_chunks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_chunks(root, n=6)
            _write_qa(root / "qa.jsonl", [_qa(gold_chunk_ids=["wiki_1003_c000"])])
            st = qatool.sample(root / "chunks.jsonl", root / "out", n=10, per_batch=5)
            self.assertEqual(st["excluded"], 1)
            self.assertEqual(st["sampled"], 5)
            self.assertNotIn("wiki_1003_c000",
                             (root / "out" / "index.tsv").read_text(encoding="utf-8"))

    def test_no_usable_chunk_raises(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kbstore.write_jsonl(root / "chunks.jsonl",
                                [{"chunk_id": "x_c000", "doc_id": "x", "title": "", "text": "短"}])
            with self.assertRaises(ValueError):
                qatool.sample(root / "chunks.jsonl", root / "out", n=5)


class AppendTest(unittest.TestCase):
    def _setup(self, td: str) -> Path:
        root = Path(td)
        _write_chunks(root, n=3)
        return root

    def test_good_batch_appends(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td)
            out = root / "out_01.jsonl"
            _write_qa(out, [_qa(), _qa(qid="wz-0002", gold_chunk_ids=["wiki_1002_c000"])])
            rep = qatool.append(out, kb_root=root)
            self.assertEqual(rep["errors"], [])
            self.assertEqual(rep["appended"], 2)
            self.assertEqual(rep["total"], 2)
            self.assertEqual(len((root / "qa.jsonl").read_text(encoding="utf-8").splitlines()), 2)

    def test_bad_batch_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td)
            out = root / "out_01.jsonl"
            _write_qa(out, [_qa(), _qa(qid="wz-0002", gold_chunk_ids=["wiki_9999_c000"])])
            rep = qatool.append(out, kb_root=root)
            self.assertTrue(rep["errors"])
            self.assertEqual(rep["appended"] if "appended" in rep else 0, 0)
            self.assertFalse((root / "qa.jsonl").exists())

    def test_qid_duplicated_with_existing_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td)
            out = root / "out_01.jsonl"
            _write_qa(out, [_qa()])
            self.assertEqual(qatool.append(out, kb_root=root)["errors"], [])
            rep = qatool.append(out, kb_root=root)
            self.assertTrue(any("qid 重复" in e for e in rep["errors"]))
            self.assertEqual(len((root / "qa.jsonl").read_text(encoding="utf-8").splitlines()), 1)


class CheckTest(unittest.TestCase):
    def _setup(self, td: str, rows: list[dict | str]) -> Path:
        root = Path(td)
        _write_chunks(root, n=3)
        _write_qa(root / "qa.jsonl", rows)
        return root

    def test_good_qa_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [
                _qa(),
                _qa(qid="wz-0002", gold_chunk_ids=["wiki_1001_c000"],
                    type="fact", reference_answer="最后注入东海"),
            ])
            rep = qatool.check(kb_root=root)
            self.assertEqual(rep["errors"], [])
            self.assertEqual(rep["n"], 2)
            self.assertEqual(rep["n_docs"], 2)
            self.assertEqual(rep["types"], {"number": 1, "fact": 1})

    def test_missing_gold_chunk(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa(gold_chunk_ids=["wiki_9999_c000"])])
            rep = qatool.check(kb_root=root)
            self.assertTrue(any("不存在" in e for e in rep["errors"]))

    def test_answer_not_in_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa(reference_answer="长江是中国第二长河")])
            rep = qatool.check(kb_root=root)
            self.assertTrue(any("找不到" in e for e in rep["errors"]))

    def test_duplicate_qid_and_bad_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa(), _qa(), "{不是 JSON"])
            rep = qatool.check(kb_root=root)
            msgs = "\n".join(rep["errors"])
            self.assertIn("qid 重复", msgs)
            self.assertIn("不是合法 JSON", msgs)

    def test_unanswerable_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa(answerable=False)])
            rep = qatool.check(kb_root=root)
            self.assertTrue(any("无答案题" in e for e in rep["errors"]))

    def test_min_n(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa()])
            rep = qatool.check(kb_root=root, min_n=10)
            self.assertTrue(any("少于" in e for e in rep["errors"]))

    def test_update_meta_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._setup(td, [_qa()])
            kbstore.write_json(root / "meta.json", {"name": "t", "n_qa": 0, "chunk_size": 300})
            rep = qatool.check(kb_root=root, update_meta=True)
            self.assertEqual(rep["errors"], [])
            meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["n_qa"], 1)
            self.assertEqual(meta["chunk_size"], 300)
            self.assertIn("逐字", meta["gold_rule"])


if __name__ == "__main__":
    unittest.main()
