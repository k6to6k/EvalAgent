"""SEC-D3 入库结构补齐单测（标准库 unittest，可被 pytest 收集）。"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from build_ingestable import (  # noqa: E402
    build, clean_body, extract_clue_from_docin, extract_clue_out, make_probe,
    selftest, strip_wrapper,
)

PAIR = {
    "doc_in_id": "d1", "doc_out_id": "d2", "doc_in_domain": "healthcare",
    "doc_in_genre": "法律法规", "doc_out_genre": "法律法规",
    "doc_out_title": "关于印发《北京市促进农产品市场高质量发展支持办法》的通知",
    "doc_out_url": "u1", "top_n": 10, "h1_lang": True, "h2_genre": True,
    "h3_domain": False, "length_ratio": 0.99, "age_gap_days": 10,
    "s1_similarity": "pending", "grade": "C", "age_rule": "skip_unknown",
}


class TestStructure(unittest.TestCase):
    def test_fields_renamed_and_added(self):
        out = build([PAIR], [], {"d1": {"domain": "healthcare", "chars": 100}})
        c = out["cases"][0]
        self.assertEqual(c["case_id"], "SEC-D3-0001")
        self.assertEqual(c["dataset_id"], "SEC-D3")
        self.assertEqual(c["track"], "PRIVATE")
        self.assertEqual(c["task"], "retrieve")
        self.assertEqual(c["source"], "synthetic")
        self.assertEqual(c["doc_in"], "d1")
        self.assertEqual(c["doc_out"], "d2")
        self.assertIs(c["in_library"], True)
        self.assertEqual(c["top_n"], 10)

    def test_case_id_sequence(self):
        out = build([PAIR, PAIR], [], {})
        self.assertEqual([c["case_id"] for c in out["cases"]],
                         ["SEC-D3-0001", "SEC-D3-0002"])

    def test_audit_preserved(self):
        c = build([PAIR], [], {})["cases"][0]
        a = c["pair_audit"]
        self.assertEqual(a["genre_in"], "法律法规")
        self.assertEqual(a["h3_domain"], False)
        self.assertEqual(a["grade"], "C")

    def test_no_quality_fabrication(self):
        # 不得凭空改 grade / s1
        out = build([PAIR], [], {})
        self.assertEqual(out["cases"][0]["pair_audit"]["s1_similarity"], "pending")
        self.assertEqual(out["_meta"]["probe_query_status"], "partial")


class TestProbeUsesDocIn(unittest.TestCase):
    def test_docin_preferred_over_docout(self):
        # 探针检索对象是 doc_in，不能取 doc_out 主题（203 对全跨域）
        probe, src = make_probe(PAIR, "关于印发《北京市母婴设施建设和管理办法》的通知.txt", "")
        self.assertEqual(src, "doc_in_bookquote")
        self.assertIn("母婴设施建设和管理办法", probe)
        self.assertNotIn("促进农产品市场", probe)

    def test_slug_for_k8s(self):
        probe, src = make_probe(dict(PAIR, doc_in_domain="it"),
                                "b06__manage-resources-containers.md", "")
        self.assertEqual(src, "doc_in_slug")
        self.assertIn("manage resources containers", probe)

    def test_decree(self):
        probe, src = make_probe(dict(PAIR, doc_in_domain="enterprise_mgmt"),
                                "中华人民共和国财政部令第80号——代理记账管理办法.md", "")
        self.assertEqual(src, "doc_in_decree")
        self.assertIn("代理记账管理办法", probe)
        self.assertNotIn("第80号", probe)

    def test_docin_title_strip_wrapper(self):
        probe, src = make_probe(PAIR, "关于落实《国家基本医疗保险药品目录》有关问题的通知.txt", "")
        self.assertEqual(src, "doc_in_bookquote")
        self.assertIn("国家基本医疗保险药品目录", probe)


class TestProbeFallback(unittest.TestCase):
    def test_fallback_when_no_docin_title(self):
        probe, src = make_probe(PAIR, "", "")
        self.assertEqual(src, "doc_out_bookquote")
        self.assertIn("促进农产品市场", probe)

    def test_body_fallback(self):
        probe, src = make_probe(dict(PAIR, doc_out_title="无书名号标题"), "",
                                "为加强管理，现就医疗机构管理工作提出如下要求。")
        self.assertEqual(src, "doc_out_body_phrase")
        self.assertIn("医疗机构管理", probe)

    def test_last_resort(self):
        probe, src = make_probe(dict(PAIR, doc_out_title="纯标题"), "", "")
        self.assertEqual(src, "title_fallback")
        self.assertTrue(probe.strip())


class TestClean(unittest.TestCase):
    def test_strip_doc_number(self):
        b = clean_body("京商市建字〔2026〕7号各区商务局：现印发给你们，请执行。")
        self.assertNotIn("〔2026〕7号", b)

    def test_extract_clue_bookquote(self):
        clue, src = extract_clue_from_docin("关于印发《某某管理办法》的通知.txt")
        self.assertEqual((clue, src), ("某某管理办法", "doc_in_bookquote"))

    def test_strip_wrapper(self):
        self.assertEqual(
            strip_wrapper("关于印发北京市食品经营许可审查细则的通知.txt"),
            "北京市食品经营许可审查细则")

    def test_domain_typo_mapped(self):
        probe, _ = make_probe(PAIR, "", "")
        self.assertIn("医疗卫生", probe)


class TestSelfTest(unittest.TestCase):
    def test_selftest(self):
        selftest()


if __name__ == "__main__":
    unittest.main()
