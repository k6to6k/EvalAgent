"""适配器 SLO 检查（scripts/slo_check.py）的判定逻辑与端到端冒烟。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import slo_check  # noqa: E402


def _results(p95: float, target: str = "whitebox-openkb") -> dict:
    return {target: {"retrieve": {"n": 100, "p50_ms": p95 - 5, "p95_ms": p95}}}


class TestEvaluate(unittest.TestCase):
    def test_within_threshold_and_baseline(self) -> None:
        report = slo_check.evaluate(_results(40.0),
                                    {"results": _results(39.0)})
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["failed"], [])

    def test_threshold_violation_fails(self) -> None:
        report = slo_check.evaluate(_results(61.0), None)
        self.assertFalse(report["ok"])
        self.assertIn("超阈值", report["failed"][0]["reasons"][0])

    def test_regression_over_15_percent_fails(self) -> None:
        report = slo_check.evaluate(_results(50.0), {"results": _results(40.0)})
        self.assertFalse(report["ok"])
        self.assertIn("慢 25.0%", report["failed"][0]["reasons"][0])

    def test_regression_under_15_percent_passes(self) -> None:
        report = slo_check.evaluate(_results(44.0), {"results": _results(40.0)})
        self.assertTrue(report["ok"], report)

    def test_missing_baseline_still_applies_threshold(self) -> None:
        report = slo_check.evaluate(_results(70.0), None)
        self.assertFalse(report["ok"])
        self.assertIsNone(report["failed"][0]["regression"])

    def test_greybox_and_blackbox_thresholds(self) -> None:
        results = {"greybox-llama": {"retrieve": {"p95_ms": 31.0}},
                   "blackbox-mock": {"retrieve": {"p95_ms": 2.0}}}
        report = slo_check.evaluate(results, None)
        self.assertEqual([c["target"] for c in report["failed"]], ["greybox-llama"])


class TestCli(unittest.TestCase):
    def test_baseline_then_compare(self) -> None:
        import bench_adapters  # slo_check.main 里 import 的是同一个模块对象

        results = {"whitebox-openkb": {"retrieve": {"n": 100, "p50_ms": 35.0, "p95_ms": 40.0}}}
        with tempfile.TemporaryDirectory() as tmp:
            baseline = Path(tmp) / "slo_baseline.json"
            argv = ["--targets", "mock", "--baseline", str(baseline)]
            with mock.patch.object(bench_adapters, "collect", return_value=results):
                self.assertEqual(slo_check.main(argv), 0)          # 只建基线
                self.assertTrue(baseline.exists())
                self.assertEqual(slo_check.main(argv), 0)          # 比较通过
                slow = {"whitebox-openkb": {"retrieve": {"p95_ms": 52.0}}}
                with mock.patch.object(bench_adapters, "collect", return_value=slow):
                    self.assertEqual(slo_check.main(argv), 1)      # 慢 30% → 拦下


if __name__ == "__main__":
    unittest.main()
