"""build_truth 单测（标准库 unittest，可被 pytest 收集）。"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from build_truth import (  # noqa: E402
    _load_k8s_manifest, build, make_out_lookup, selftest, sha, snapshot_ref,
)

PACK = {"a": {"text_sha256": "h1"}, "b": {"text_sha256": "h2"}}
PAIR = {
    "pair_id": "p1", "doc_in_id": "a", "doc_out_id": "X1", "doc_out_title": "t1",
    "h1_lang": True, "h2_genre": True, "h3_domain": False, "age_gap_days": 30,
}


def body_of(oid, title):
    return "body-of-" + oid


class TestTruth(unittest.TestCase):
    def test_membership_ok(self):
        rows, st = build([PAIR], PACK, body_of, {"h1", "h2"}, snapshot_ref(PACK))
        self.assertEqual(st["membership_verified"], 1)
        self.assertEqual(st["docout_collision"], 0)
        self.assertIs(rows[0]["doc_out_in_snapshot"], False)
        self.assertIs(rows[0]["membership_verified"], True)

    def test_distribution_false_when_cross_domain(self):
        _, st = build([PAIR], PACK, body_of, {"h1", "h2"}, snapshot_ref(PACK))
        self.assertEqual(st["distribution_verified"], 0)  # h3 False

    def test_distribution_true_same_domain(self):
        p = dict(PAIR, h3_domain=True)
        _, st = build([p], PACK, body_of, {"h1", "h2"}, snapshot_ref(PACK))
        self.assertEqual(st["distribution_verified"], 1)

    def test_hash_collision_blocks_membership(self):
        colliding = lambda oid, title: "x"  # noqa: E731
        _, st = build([PAIR], PACK, colliding, {sha("x")}, snapshot_ref(PACK))
        self.assertEqual(st["docout_collision"], 1)
        self.assertEqual(st["membership_verified"], 0)

    def test_doc_out_is_inpool_id_blocks_membership(self):
        p = dict(PAIR, doc_out_id="b")
        _, st = build([p], PACK, body_of, {"h1", "h2"}, snapshot_ref(PACK))
        self.assertEqual(st["membership_verified"], 0)

    def test_doc_in_not_in_snapshot_blocks_membership(self):
        p = dict(PAIR, doc_in_id="zzz")
        _, st = build([p], PACK, body_of, {"h1", "h2"}, snapshot_ref(PACK))
        self.assertEqual(st["docin_in_snapshot"], 0)
        self.assertEqual(st["membership_verified"], 0)

    def test_docout_sha_missing_tracked(self):
        _, st = build([PAIR], PACK, lambda o, t: None, {"h1"}, snapshot_ref(PACK))
        self.assertEqual(st["docout_sha_missing"], 1)

    def test_date_gate(self):
        p90 = dict(PAIR, age_gap_days=90)
        p91 = dict(PAIR, age_gap_days=91)
        _, s1 = build([p90, p91], PACK, body_of, {"h1"}, snapshot_ref(PACK))
        self.assertEqual(s1["date_known"], 2)
        self.assertEqual(s1["date_le_90"], 1)

    def test_snapshot_ref_stable(self):
        self.assertEqual(snapshot_ref(PACK), snapshot_ref(dict(reversed(list(PACK.items())))))

    def test_selftest(self):
        selftest()


class TestK8sManifest(unittest.TestCase):
    """K8s 池文件名与标题不一致时，靠 manifest 的 doc_id/url 定位。"""

    def setUp(self):
        import csv
        import tempfile
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "docs"))
        # 两篇：一篇文件名把 / 去掉，一篇正常
        for fn in ("IPv4IPv6 双协议栈.txt", "正常标题.txt"):
            with open(os.path.join(self.tmp, "docs", fn), "w", encoding="utf-8") as f:
                f.write(fn + " 正文")
        self.csv = os.path.join(self.tmp, "manifest.csv")
        with open(self.csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["doc_id", "title", "doc_type", "domain", "chars", "published_at",
                        "license", "source_url"])
            w.writerow(["PUBK8S-1", "IPv4/IPv6 双协议栈", "操作手册", "it", "10", "2026-09-05",
                        "CC-BY-4.0", "https://k8s/1"])
            w.writerow(["PUBK8S-2", "正常标题", "操作手册", "it", "10", "2026-09-05",
                        "CC-BY-4.0", "https://k8s/2"])

    def test_manifest_maps_docid_and_url(self):
        m = _load_k8s_manifest(self.csv)
        self.assertEqual(m["PUBK8S-1"], "IPv4IPv6 双协议栈.txt")
        self.assertEqual(m["https://k8s/2"], "正常标题.txt")

    def test_lookup_resolves_slash_title(self):
        body_of = make_out_lookup(None, os.path.join(self.tmp, "docs"), self.csv)
        self.assertIn("正文", body_of("PUBK8S-1", "IPv4/IPv6 双协议栈"))
        self.assertIsNone(body_of("PUBK8S-9", "不存在"))

    def test_lookup_without_manifest_falls_back(self):
        body_of = make_out_lookup(None, os.path.join(self.tmp, "docs"), None)
        # 无 manifest 时按 title 直连，正常标题可命中；
        # 带 / 的标题靠去斜杠兜底也能命中，不存在的标题才返回 None
        self.assertIn("正文", body_of("PUBK8S-2", "正常标题"))
        self.assertIn("正文", body_of("PUBK8S-1", "IPv4/IPv6 双协议栈"))
        self.assertIsNone(body_of("PUBK8S-9", "根本不存在"))


if __name__ == "__main__":
    unittest.main()
