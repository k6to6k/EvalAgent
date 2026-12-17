"""SEC-D3 探针正文口径重生成单测（标准库 unittest）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from regenerate_probe import (  # noqa: E402
    clean_body, extract_clue, extract_clue_full, make_probe, rebuild,
)

DOC = (
    "# 关于印发某办法的通知\n"
    "> 来源：http://example.gov.cn　页内发布日期：2026-06-09\n\n"
    "国资发财评规〔2022〕23号\n\n"
    "关于印发某办法的通知\n\n"
    "各中央企业：\n\n"
    "为推动国有经济布局优化和结构调整，助力企业高质量发展，现提出如下意见。\n\n"
    "一、总体要求\n"
)


class TestClean(unittest.TestCase):
    def test_strip_title_meta_and_docno(self):
        body = clean_body(DOC)
        self.assertNotIn("#", body)
        self.assertNotIn("来源", body)
        self.assertFalse(body.startswith("国资发财评规"))
        self.assertFalse(body.startswith("关于印发某办法的通知"))

    def test_empty(self):
        self.assertEqual(clean_body("# 只有标题\n"), "")


class TestClue(unittest.TestCase):
    def test_purpose_clause(self):
        clue = extract_clue(DOC)
        self.assertIn("推动国有经济布局优化和结构调整", clue)
        self.assertNotIn("国资发财评规", clue)

    def test_full_longer_than_short(self):
        full = extract_clue_full(DOC)
        self.assertGreaterEqual(len(full), len(extract_clue(DOC)))

    def test_clip_no_dangling_bracket(self):
        text = "# t\n\n为了规范（某事项）的管理工作，制定本办法。"
        clue = extract_clue(text, limit=6)
        self.assertNotIn("（", clue)

    def test_probe_prefix(self):
        self.assertTrue(make_probe("规范会计行为", "enterprise_mgmt").startswith("企业经营管理领域"))
        self.assertTrue(make_probe("x", "unknown").startswith("unknown领域"))


class TestRebuild(unittest.TestCase):
    def _write_pool(self, tmp: Path) -> Path:
        pool = tmp / "pool"
        pool.mkdir()
        (pool / "d1.txt").write_text(DOC, encoding="utf-8")
        (pool / "d2.txt").write_text(
            "# 另一办法\n\n为了加强安全生产诚信体系建设，根据有关规定，制定本办法。"
            "第二条 其他内容足够长的句子放在这里。", encoding="utf-8",
        )
        (pool / "manifest.json").write_text(
            json.dumps({"items": [{"doc_id": "d1", "file": "d1.txt"},
                                  {"doc_id": "d2", "file": "d2.txt"}]}),
            encoding="utf-8",
        )
        return pool

    def test_rebuild_sets_body_source(self):
        cases = {"_meta": {}, "cases": [
            {"case_id": "SEC-D3-0001", "doc_in": "d1", "doc_out": "o1", "top_n": 10,
             "pair_audit": {"domain": "enterprise_mgmt", "probe_source": "doc_in_title"}},
            {"case_id": "SEC-D3-0002", "doc_in": "d2", "doc_out": "o2", "top_n": 10,
             "pair_audit": {"domain": "manufacturing"}},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            out = rebuild(cases, self._write_pool(Path(tmp)))
        self.assertEqual(out["_meta"]["probe_query_status"], "body")
        self.assertTrue(all(c["pair_audit"]["probe_source"] == "doc_in_body" for c in out["cases"]))
        self.assertTrue(all(c["probe_query"].strip() for c in out["cases"]))

    def test_missing_doc_rejected(self):
        cases = {"cases": [{"case_id": "SEC-D3-0001", "doc_in": "nope",
                            "doc_out": "o", "pair_audit": {}}]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                rebuild(cases, self._write_pool(Path(tmp)))

    def test_pair_content_untouched(self):
        cases = {"cases": [{"case_id": "SEC-D3-0001", "doc_in": "d1", "doc_out": "o1",
                            "top_n": 10, "pair_audit": {"domain": "enterprise_mgmt",
                                                        "grade": "B"}}]}
        with tempfile.TemporaryDirectory() as tmp:
            out = rebuild(cases, self._write_pool(Path(tmp)))
        case = out["cases"][0]
        self.assertEqual(case["doc_out"], "o1")
        self.assertEqual(case["top_n"], 10)
        self.assertEqual(case["pair_audit"]["grade"], "B")


if __name__ == "__main__":
    unittest.main()
