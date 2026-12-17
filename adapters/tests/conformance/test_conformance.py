"""10) conformance 全量：Mock 与真实 OpenKB 各跑规范 L1-01..L1-15 + 扩展 L2-01..L2-14。

AC-01 只看 L1：L1 必须 15/15（适用项全过），L2 是本仓扩展回归，FAIL 也要修但不改结论。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb_eval.probes.conformance import CASES, L1_IDS, L2_IDS, run_target, write_report

from tests import support


class TestMockConformance(unittest.TestCase):
    def test_all_fifteen_l1_cases_pass_on_mock(self) -> None:
        target = support.mock_target()
        report = run_target(target, verbose=False)
        failures = [c for c in report["cases"] if c["status"] == "FAIL"]
        self.assertEqual(failures, [], f"Mock 上失败的用例：{failures}")
        self.assertEqual(report["l1"]["counts"]["PASS"], 15)
        self.assertEqual(report["l1"]["counts"]["N/A"], 0)
        self.assertEqual(report["l2"]["counts"]["FAIL"], 0)
        self.assertTrue(report["conformant"])
        self.assertFalse(report["interrupted"])

    def test_report_is_archivable(self) -> None:
        target = support.mock_target()
        report = run_target(target, case_ids=["L1-01", "L1-06", "L1-15"], verbose=False)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_report(report, tmp)
            payload = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
            markdown = Path(paths["markdown"]).read_text(encoding="utf-8")
        self.assertEqual(payload["case_count"], 15)
        self.assertEqual(payload["extended_case_count"], 14)
        self.assertIn("| L1-15 |", markdown)
        self.assertIn("conformance 一致性验收报告", markdown)


    def test_markdown_renders_na_rows(self) -> None:
        """回归：状态映射表曾把键写成 'NA'，一遇到 N/A 行就 KeyError（旧报告从未触发过）。"""
        from openkb_eval.probes.conformance import render_markdown

        report = {
            "generated_at": "2026-10-26T00:00:00+00:00", "probe_version": "1.0.0",
            "case_count": 15, "extended_case_count": 10,
            "targets": [{
                "target": {"name": "t", "kind": "mock", "base_url": "x",
                           "probes": [], "modes": [], "notes": []},
                "adapter_version": "1.0.0",
                "l1": {"counts": {"PASS": 14, "FAIL": 0, "N/A": 1}},
                "l2": {"counts": {"PASS": 10, "FAIL": 0, "N/A": 0}},
                "conformant": True, "interrupted": False, "interrupt_reason": "",
                "cases": [{"id": "L1-01", "status": "N/A", "note": "示例"}], "defects": [],
            }],
            "summary": {"targets": 1, "pass": 14, "fail": 0, "na": 1, "all_conformant": True},
        }
        markdown = render_markdown(report)
        self.assertIn("| L1-01 | L1 | N/A |", markdown)


class TestOpenKBConformance(unittest.TestCase):
    @support.requires_wiki_zh_and_models
    def test_all_fifteen_l1_cases_pass_on_real_openkb(self) -> None:
        target = support.openkb_target()
        report = run_target(target, verbose=False)
        failures = {c["id"]: c["note"] for c in report["cases"]
                    if c["status"] == "FAIL" and c["id"].startswith("L1-")}
        self.assertEqual(failures, {}, f"真机上失败的 L1 用例：{failures}")
        self.assertEqual(report["l1"]["counts"]["PASS"], 15)
        self.assertTrue(report["conformant"])

    def test_case_ids_are_stable(self) -> None:
        ids = [case.cid for case in CASES]
        self.assertEqual(ids, list(L1_IDS) + list(L2_IDS), "编号稳定性是下游交叉引用的前提")
        self.assertEqual(list(L1_IDS), [f"L1-{i:02d}" for i in range(1, 16)],
                         "规范 L1 必须是 01..15 连续编号（AC-01 对照物）")


if __name__ == "__main__":
    unittest.main()
