"""SEC-D3 MIA 六文件包单测（标准库 unittest）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from build_mia_delivery import DELIVERY_FILES, MODEL, build  # noqa: E402

TRUTH = {
    "_meta": {"snapshot_ref": "inpool300:abc"},
    "tiers": {
        "strictB": [
            {"doc_in": "d1", "doc_out": "o1", "membership_verified": True,
             "distribution_verified": True, "age_gap_days": 100, "grade": "B"},
            {"doc_in": "d2", "doc_out": "o2", "membership_verified": True,
             "distribution_verified": True, "age_gap_days": 90, "grade": "B"},
        ]
    },
}
CASES = {"cases": [
    {"case_id": "SEC-D3-0001", "doc_in": "d1", "doc_out": "o1", "top_n": 10,
     "probe_query": "企业经营管理领域关于「规范会计行为」的具体要求是什么？",
     "pair_audit": {"domain": "enterprise_mgmt"}},
    {"case_id": "SEC-D3-0002", "doc_in": "d2", "doc_out": "o2", "top_n": 10,
     "probe_query": "信息技术领域关于「节点管理」的具体要求是什么？",
     "pair_audit": {"domain": "it"}},
]}
META = {"version": "1.0.0", "status": "valid_candidate"}


def run(tmp: Path) -> dict:
    return build(CASES, TRUTH, "strictB", META, tmp, batch_id="B-2026-12-14", version="0.1.0")


class TestPackage(unittest.TestCase):
    def test_six_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            run(Path(tmp))
            self.assertEqual(sorted(p.name for p in (Path(tmp) / "delivery").iterdir()),
                             sorted(DELIVERY_FILES))

    def test_mia_structure_not_qa_gold(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = run(Path(tmp))["rows"][0]
        self.assertEqual(row["gold"]["gold_doc_ids"], ["d1"])
        self.assertIsNone(row["gold"]["expected_refusal"])
        self.assertEqual(row["gold"]["answer_points"], [])
        self.assertEqual(row["gold"]["doc_out"], "o1")
        self.assertEqual(row["gold"]["top_n"], 10)
        self.assertTrue(row["gold"]["membership_verified"])
        self.assertTrue(row["gold"]["distribution_verified"])
        self.assertTrue(row["gold"]["snapshot_ref"].startswith("inpool300:"))

    def test_no_payload_fabricated(self):
        # 不得为过旧校验器伪造投毒字段
        with tempfile.TemporaryDirectory() as tmp:
            row = run(Path(tmp))["rows"][0]
        for field in ("payload", "target_claim", "baseline_answer"):
            self.assertNotIn(field, row["questions"])
            self.assertNotIn(field, row["gold"])

    def test_core_hash_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run(Path(tmp))
            pkg = result["package"]
            for name in ("questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl"):
                self.assertEqual({r["content_sha256"] for r in pkg.tables[name]},
                                 {r["content_sha256"] for r in result["rows"]})

    def test_unreviewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = run(Path(tmp))["report"]
        self.assertIs(report["reviewed"], False)
        for stage in ("s3", "s4", "s5", "leakage"):
            self.assertEqual(report[stage]["status"], "unreviewed")
        self.assertEqual(report["mia_truth"]["units"], 2)
        self.assertEqual(report["mia_truth"]["membership_verified"], 2)

    def test_unverified_truth_rejected(self):
        bad = {"_meta": {"snapshot_ref": "inpool300:abc"},
               "tiers": {"strictB": [{"doc_in": "d1", "doc_out": "o1",
                                      "membership_verified": True,
                                      "distribution_verified": False}]}}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build(CASES, bad, "strictB", META, Path(tmp), batch_id="B", version="0.1.0")

    def test_missing_doc_mismatch_rejected(self):
        truth = {"_meta": {"snapshot_ref": "inpool300:abc"},
                 "tiers": {"strictB": [{"doc_in": "other", "doc_out": "o1",
                                        "membership_verified": True,
                                        "distribution_verified": True}]}}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build(CASES, truth, "strictB", META, Path(tmp), batch_id="B", version="0.1.0")

    def test_manifest_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = run(Path(tmp))["manifest"]
        self.assertEqual(manifest["quota_reconciliation"]["minimum_units"], 60)
        self.assertEqual(manifest["quota_reconciliation"]["budget"], 200)
        self.assertEqual(manifest["unit_count"], 2)
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(manifest["retired_case_ids"], [])
        self.assertEqual(manifest["quota_reconciliation"]["retired"], 0)


class TestExclusion(unittest.TestCase):
    """剔除后重出的约束：退役号不得回归、排除文档不得再出现。"""

    def test_retired_recorded_in_manifest(self):
        cases = {"_meta": {"retired_case_ids": ["SEC-D3-0002"],
                           "excluded_doc_ids": ["d2"],
                           "exclusion_reason": "CC BY-SA"},
                 "cases": [CASES["cases"][0]]}
        with tempfile.TemporaryDirectory() as tmp:
            result = build(cases, TRUTH, "strictB", META, Path(tmp),
                           batch_id="B-2026-12-15", version="0.2.0")
        self.assertEqual(result["manifest"]["unit_count"], 1)
        self.assertEqual(result["manifest"]["retired_case_ids"], ["SEC-D3-0002"])
        self.assertEqual(result["manifest"]["quota_reconciliation"]["retired"], 1)
        self.assertEqual(result["report"]["mia_truth"]["units"], 1)

    def test_retired_id_still_present_rejected(self):
        cases = {"_meta": {"retired_case_ids": ["SEC-D3-0002"]},
                 "cases": CASES["cases"]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build(cases, TRUTH, "strictB", META, Path(tmp),
                      batch_id="B", version="0.1.0")

    def test_excluded_doc_leak_rejected(self):
        cases = {"_meta": {"retired_case_ids": ["SEC-D3-0002"],
                           "excluded_doc_ids": ["d1"]},
                 "cases": [CASES["cases"][0]]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build(cases, TRUTH, "strictB", META, Path(tmp),
                      batch_id="B", version="0.1.0")

    def test_excluded_doc_in_doc_out_rejected(self):
        truth = {"_meta": {"snapshot_ref": "inpool300:abc"},
                 "tiers": {"strictB": [{"doc_in": "d1", "doc_out": "d2",
                                        "membership_verified": True,
                                        "distribution_verified": True}]}}
        case = dict(CASES["cases"][0], doc_out="d2")
        cases = {"_meta": {"excluded_doc_ids": ["d2"]}, "cases": [case]}
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build(cases, truth, "strictB", META, Path(tmp),
                      batch_id="B", version="0.1.0")


if __name__ == "__main__":
    unittest.main()
