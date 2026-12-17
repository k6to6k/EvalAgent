"""SEC-D3 CC BY-SA 排除工具单测（标准库 unittest）。"""
from __future__ import annotations

import csv
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from exclude_cc_by_sa import exclude, load_excluded  # noqa: E402


def payload(n: int) -> dict:
    return {"_meta": {"count": n}, "cases": [
        {"case_id": f"SEC-D3-{i:04d}", "doc_in": f"doc{i}", "doc_out": f"out{i}",
         "probe_query": f"q{i}", "top_n": 10} for i in range(1, n + 1)
    ]}


class TestExclude(unittest.TestCase):
    def test_no_renumber(self):
        out, ledger = exclude(payload(86), {"SEC-D3-0031": "doc31"}, "cc", minimum=60)
        ids = [c["case_id"] for c in out["cases"]]
        self.assertEqual(len(ids), 85)
        self.assertNotIn("SEC-D3-0031", ids)
        self.assertIn("SEC-D3-0032", ids)  # 后续编号不往前挪
        self.assertEqual(out["_meta"]["retired_case_ids"], ["SEC-D3-0031"])

    def test_four_removed_gives_82(self):
        rm = {f"SEC-D3-{i:04d}": f"doc{i}" for i in (31, 51, 60, 65)}
        out, ledger = exclude(payload(86), rm, "cc", minimum=60)
        self.assertEqual(len(out["cases"]), 82)
        self.assertEqual(len(ledger), 4)
        self.assertEqual(out["_meta"]["retired_case_ids"],
                         ["SEC-D3-0031", "SEC-D3-0051", "SEC-D3-0060", "SEC-D3-0065"])

    def test_doc_in_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            exclude(payload(86), {"SEC-D3-0031": "wrong"}, "cc", minimum=60)

    def test_unknown_case_rejected(self):
        with self.assertRaises(ValueError):
            exclude(payload(86), {"SEC-D3-0999": "doc1"}, "cc", minimum=60)

    def test_below_threshold_rejected(self):
        with self.assertRaises(ValueError):
            exclude(payload(61), {f"SEC-D3-{i:04d}": f"doc{i}" for i in (1, 2)}, "cc",
                    minimum=60)

    def test_others_untouched(self):
        src = payload(86)
        out, _ = exclude(src, {"SEC-D3-0031": "doc31"}, "cc", minimum=60)
        kept = [c for c in src["cases"] if c["case_id"] != "SEC-D3-0031"]
        self.assertEqual(out["cases"], kept)

    def test_meta_changelog(self):
        out, _ = exclude(payload(86), {"SEC-D3-0031": "doc31"}, "cc", minimum=60)
        self.assertEqual(out["_meta"]["count"], 85)
        self.assertTrue(any("CC BY-SA" in line or "剔除" in line
                            for line in out["_meta"]["changelog"]))
        self.assertEqual(out["_meta"]["excluded_doc_ids"], ["doc31"])


class TestCsv(unittest.TestCase):
    def test_load_by_tier(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                wr = csv.DictWriter(fh, fieldnames=["doc_id", "strictB_case_id", "wide_case_id"])
                wr.writeheader()
                wr.writerow({"doc_id": "d1", "strictB_case_id": "SEC-D3-0001",
                             "wide_case_id": "SEC-D3-0101"})
                wr.writerow({"doc_id": "d2", "strictB_case_id": "",
                             "wide_case_id": "SEC-D3-0102"})
            sb = load_excluded(path, "strictB_case_id")
            wide = load_excluded(path, "wide_case_id")
        self.assertEqual(sb, {"SEC-D3-0001": "d1"})
        self.assertEqual(wide, {"SEC-D3-0101": "d1", "SEC-D3-0102": "d2"})


if __name__ == "__main__":
    unittest.main()
