"""R2 回归/周报与 R5 归因证据包。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openkb_eval.report import r2_regression, r5_rootcause

from tests.unit import agent_fixtures as fx


class TestCompareRuns(unittest.TestCase):
    def _run(self, run_id: str, metrics: list[dict]) -> dict:
        return fx.make_run(run_id, "2026-10-10T10:00:00+08:00", metrics)

    def test_statuses(self) -> None:
        baseline = self._run("RUN-A", [
            fx.metric("M1-02", 0.55), fx.metric("M1-04", 0.70),
            fx.metric("M1-16", 1.0, target=1.0), fx.metric("M1-13", 0.0,
                                                          target=0.0, direction="<="),
        ])
        current = self._run("RUN-B", [
            fx.metric("M1-02", 0.48), fx.metric("M1-04", 0.75),
            fx.metric("M1-16", None, light="na"), fx.metric("M1-13", 0.0,
                                                            target=0.0, direction="<="),
            fx.metric("M1-08", 0.8),
        ])
        diff = r2_regression.compare_runs(baseline, current, threshold=0.02)
        rows = diff["rows"]
        self.assertEqual(rows["M1-02"]["status"], "degraded")
        self.assertEqual(rows["M1-04"]["status"], "improved")
        self.assertEqual(rows["M1-16"]["status"], "missing")
        self.assertEqual(rows["M1-13"]["status"], "flat")
        self.assertEqual(rows["M1-08"]["status"], "new")
        self.assertTrue(diff["comparable"])
        markdown = r2_regression.render_markdown(diff)
        self.assertIn("M1-02", markdown)
        self.assertIn("degraded", markdown)

    def test_different_dataset_versions_warn(self) -> None:
        left = self._run("RUN-A", [fx.metric("M1-02", 0.55)])
        right = self._run("RUN-B", [fx.metric("M1-02", 0.48)])
        right["dataset"] = {**right["dataset"], "sha256": "ffffffff"}
        diff = r2_regression.compare_runs(left, right)
        self.assertFalse(diff["comparable"])
        self.assertTrue(diff["warnings"])


class TestWeekly(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_weekly_compares_previous_week(self) -> None:
        fx.export(self.home, [
            fx.make_run("RUN-20261015-0001", "2026-10-15T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55, light="green", ci=(0.50, 0.60))]),
            fx.make_run("RUN-20261022-0001", "2026-10-22T10:00:00+08:00",
                        [fx.metric("M1-02", 0.48, light="red", ci=(0.43, 0.53))]),
        ])
        report = r2_regression.weekly("wiki_zh", "2026-W43", home=self.home)
        self.assertTrue(report["available"])
        item = next(row for row in report["items"] if row["metric_id"] == "M1-02")
        self.assertEqual(item["status"], "degraded")
        self.assertEqual(item["previous_point"], 0.55)
        paths = r2_regression.write_weekly(report, self.home / "reports")
        self.assertTrue(Path(paths["json"]).is_file())
        self.assertIn("R2 水位周报", Path(paths["md"]).read_text(encoding="utf-8"))

    def test_week_bounds_rejects_bad_format(self) -> None:
        with self.assertRaises(ValueError):
            r2_regression.week_bounds("2026-11")


class TestRootCause(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.changelog = self.home / "changelog"
        self.changelog.mkdir()
        self._env = mock.patch.dict(os.environ,
                                    {"OPENKB_CHANGELOG_DIR": str(self.changelog)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _events(self, row: dict) -> None:
        with (self.changelog / "wiki_zh.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_build_returns_evidence_not_conclusion(self) -> None:
        fx.export(self.home, [
            fx.make_run("RUN-20261015-0001", "2026-10-15T10:00:00+08:00",
                        [fx.metric("M1-16", 0.5, target=1.0, light="red")]),
            fx.make_run("RUN-20261022-0001", "2026-10-22T10:00:00+08:00",
                        [fx.metric("M1-16", 0.2, target=1.0, light="red")]),
        ])
        self._events({"event_id": "CHG-20261018-0001", "at": "2026-10-18T09:00:00+08:00",
                      "op": "embedding_change", "kb": "wiki_zh", "detail": "换模型",
                      "before": {"dim": 768}, "after": {"dim": 1024}})
        report = r5_rootcause.build("wiki_zh", home=self.home)
        self.assertNotIn("conclusion", report)
        self.assertNotIn("candidates", report)
        self.assertEqual(len(report["changed"]), 1)
        self.assertEqual(report["changed"][0]["metric_id"], "M1-16")
        self.assertEqual(report["changed"][0]["delta"], -0.3)
        self.assertEqual(report["counts"]["changelog_events"], 1)
        self.assertEqual(report["evidence"]["changelog"][0]["event_id"],
                         "CHG-20261018-0001")
        markdown = r5_rootcause.render_markdown(report)
        self.assertIn("R5 归因证据包", markdown)
        paths = r5_rootcause.write({**report}, self.home / "reports")
        self.assertTrue(Path(paths["json"]).is_file())

    def test_no_changelog_is_explicit_in_notes(self) -> None:
        fx.export(self.home, [
            fx.make_run("RUN-20261015-0001", "2026-10-15T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55)]),
            fx.make_run("RUN-20261022-0001", "2026-10-22T10:00:00+08:00",
                        [fx.metric("M1-02", 0.45)]),
        ])
        report = r5_rootcause.build("wiki_zh", home=self.home)
        self.assertTrue(report["notes"])
        self.assertTrue(any("变更日志" in note for note in report["notes"]))
        self.assertFalse(report["evidence"]["changelog"])


if __name__ == "__main__":
    unittest.main()
