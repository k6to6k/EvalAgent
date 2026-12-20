"""指标快照：RUN → SNAP-…、去重、趋势、N/A 与 bench 来源。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb_eval.report import snapshot
from tests.unit import agent_fixtures as fx


class TestSnapshotExport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_dedupes_and_numbers_sequentially(self) -> None:
        runs = [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55, light="yellow")]),
            fx.make_run("RUN-20261017-0001", "2026-10-17T10:00:00+08:00",
                        [fx.metric("M1-02", 0.51, light="yellow", ci=(0.46, 0.56))]),
        ]
        first = fx.export(self.home, runs)
        self.assertEqual(first["exported"], 2)
        self.assertEqual(first["by_kb"], {"wiki_zh": 2})

        second = fx.export(self.home, runs)
        self.assertEqual(second["exported"], 0)
        self.assertEqual(second["skipped_existing"], 2)

        rows = snapshot.read("wiki_zh", home=self.home, limit=0)
        ids = sorted(row["snapshot_id"] for row in rows)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[0][-4:], "0001")
        self.assertEqual(ids[1][-4:], "0002")

    def test_na_snapshot_is_exported_but_not_trended(self) -> None:
        runs = [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55)]),
            fx.make_run("RUN-20261017-0001", "2026-10-17T10:00:00+08:00",
                        [fx.metric("M1-02", None, light="na")]),
        ]
        fx.export(self.home, runs)
        rows = snapshot.read("wiki_zh", home=self.home, limit=0)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]["point"])
        self.assertEqual(rows[0]["na_reason"], "缺字段")
        result = snapshot.trend("wiki_zh", "M1-02", home=self.home)
        self.assertEqual(result["n"], 1)
        self.assertEqual(result["latest"]["point"], 0.55)

    def test_trend_counts_consecutive_declines(self) -> None:
        runs = [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55, ci=(0.50, 0.60))]),
            fx.make_run("RUN-20261017-0001", "2026-10-17T10:00:00+08:00",
                        [fx.metric("M1-02", 0.51, ci=(0.46, 0.56))]),
            fx.make_run("RUN-20261024-0001", "2026-10-24T10:00:00+08:00",
                        [fx.metric("M1-02", 0.48, light="red", ci=(0.43, 0.53))]),
        ]
        fx.export(self.home, runs)
        result = snapshot.trend("wiki_zh", "M1-02", home=self.home)
        self.assertTrue(result["available"])
        self.assertEqual(result["consecutive_declines"], 2)
        self.assertEqual(result["delta"], -0.03)
        self.assertEqual(result["latest"]["light"], "red")
        self.assertEqual(result["lights"][-1]["light"], "red")

    def test_trend_exposes_series_for_line_chart(self) -> None:
        runs = [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric("M1-02", 0.55)]),
            fx.make_run("RUN-20261017-0001", "2026-10-17T10:00:00+08:00",
                        [fx.metric("M1-02", 0.10, light="red")]),
            fx.make_run("RUN-20261024-0001", "2026-10-24T10:00:00+08:00",
                        [fx.metric("M1-02", 0.52)]),
        ]
        fx.export(self.home, runs)
        result = snapshot.trend("wiki_zh", "M1-02", home=self.home)
        series = result["series"]
        self.assertEqual(len(series), 3)
        self.assertEqual([p["point"] for p in series], [0.55, 0.10, 0.52])
        self.assertEqual(series[0]["run_id"], "RUN-20261010-0001")
        self.assertTrue(all("run_at" in p and "light" in p for p in series))

    def test_bench_report_becomes_prefixed_snapshot(self) -> None:
        report = {
            "benchmark": {"name": "pub", "version": "1.0.0", "corpus_sha256": "abcd1234",
                          "qrels_sha256": "efgh5678", "query_count": 2},
            "system": {"adapter": "openkb", "kb": "wiki_zh", "label": "dense", "k": 10},
            "run": {"started_at": "2026-10-25T10:00:00+08:00", "status": "ok"},
            "metrics": {"recall@5": {"value": 0.9, "n": 2,
                                     "ci": {"low": 0.8, "high": 1.0, "method": "bootstrap"}}},
        }
        bench_dir = self.home / "benchmarks"
        bench_dir.mkdir(parents=True)
        (bench_dir / "bench_pub_20261025.json").write_text(
            json.dumps(report), encoding="utf-8")
        result = snapshot.export(bench_dir, home=self.home, source="bench")
        self.assertEqual(result["exported"], 1)
        row = snapshot.read("wiki_zh", home=self.home, limit=1)[0]
        self.assertEqual(row["source"], "bench")
        self.assertEqual(row["metric_id"], "B:recall@5")
        self.assertIsNone(row["target"])
        self.assertEqual(row["dataset_version"], "pub@1.0.0+efgh5678")

    def test_kb_filter(self) -> None:
        runs = [
            fx.make_run("RUN-20261010-0001", "2026-10-10T10:00:00+08:00",
                        [fx.metric()], kb="a"),
            fx.make_run("RUN-20261010-0002", "2026-10-10T11:00:00+08:00",
                        [fx.metric()], kb="b"),
        ]
        runs_dir = self.home / "runs"
        for run in runs:
            fx.write_run(runs_dir, run)
        result = snapshot.export(runs_dir, home=self.home, kb="a")
        self.assertEqual(result["by_kb"], {"a": 1})
        self.assertEqual(snapshot.kbs(self.home), ["a"])


if __name__ == "__main__":
    unittest.main()
