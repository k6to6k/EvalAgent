"""指标变化日志（eval/metrics/<kb>.jsonl）的单元测试。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from openkb_eval.cli.main import main
from openkb_eval.report import metric_log as ml


def make_result(started: str, metrics: dict[str, float], *, kb: str = "wiki_zh",
                adapter: str = "openkb", name: str = "pub-zh-wiki-v1",
                version: str = "1.0.0", status: str = "ok") -> dict:
    return {
        "benchmark": {"name": name, "version": version,
                      "corpus_sha256": "a" * 64, "qrels_sha256": "b" * 64,
                      "query_count": 192},
        "system": {"adapter": adapter, "kb": kb, "label": f"{adapter}-dense",
                   "retriever": "dense", "k": 10},
        "run": {"started_at": started, "status": status, "n_queries": 192, "n_failed": 0},
        "metrics": {key: {"value": value, "n": 192, "ci": {"low": value, "high": value}}
                    for key, value in metrics.items()},
    }


class MetricLogCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "benchmarks"
        self.out.mkdir()
        self.chlog = self.root / "changelog"
        self.chlog.mkdir()
        self.mlog = self.root / "metrics"
        self.env = mock.patch.dict(os.environ, {
            "OPENKB_CHANGELOG_DIR": str(self.chlog),
            "OPENKB_METRIC_LOG_DIR": str(self.mlog),
        })
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    # ------------------------------------------------------------ 构造
    def write_run(self, result: dict, name: str = "bench_prev.json") -> Path:
        path = self.out / name
        path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        return path

    def write_event(self, at: str, *, op: str = "build", event_id: str = "CHG-20261120-0001",
                    kb: str = "wiki_zh", ephemeral: bool = False) -> None:
        event = {"event_id": event_id, "at": at, "op": op, "kb": kb, "detail": "重建语料"}
        if ephemeral:
            event["ephemeral"] = True
        with (self.chlog / f"{kb}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def log_rows(self, kb: str = "wiki_zh") -> list[dict]:
        path = self.mlog / f"{kb}.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    # ------------------------------------------------------------ 用例
    def test_delta_and_writes_recorded(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.97}))
        self.write_event("2026-11-20T09:30:00+00:00")
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        # CLI 是先写报告再记日志：本次自己的归档也在目录里，不能被当成"上一次"
        self.write_run(current, "bench_current.json")

        record = ml.record_change(current, self.out)
        self.assertIsNotNone(record)
        assert record is not None
        self.assertTrue(record["event_id"].startswith(
            f"MCH-{datetime.now().strftime('%Y%m%d')}-"))
        self.assertEqual(record["delta"], {"recall@10": 0.01})
        self.assertTrue(record["changed"])
        self.assertEqual([w["op"] for w in record["writes"]], ["build"])
        self.assertEqual(record["n_writes"], 1)
        self.assertEqual(record["before"]["metrics"]["recall@10"]["value"], 0.97)
        self.assertEqual(len(self.log_rows()), 1)
        self.assertEqual(self.log_rows()[0]["event_id"], record["event_id"])

    def test_no_baseline_writes_nothing(self) -> None:
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        self.assertIsNone(ml.record_change(current, self.out))
        self.assertEqual(self.log_rows(), [])

    def test_unchanged_and_no_writes_writes_nothing(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.98}))
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        self.assertIsNone(ml.record_change(current, self.out))
        self.assertEqual(self.log_rows(), [])

    def test_writes_without_metric_change_still_recorded(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.98}))
        self.write_event("2026-11-20T09:30:00+00:00", event_id="CHG-20261120-0007")
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        record = ml.record_change(current, self.out)
        assert record is not None
        self.assertFalse(record["changed"])
        self.assertEqual(record["delta"], {})
        self.assertEqual(record["n_writes"], 1)
        self.assertEqual(record["n_persistent_writes"], 1)

    def test_ephemeral_inject_is_flagged(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.98}))
        self.write_event("2026-11-20T09:30:00+00:00", op="inject", event_id="CHG-20261120-0008",
                         ephemeral=True)
        record = ml.record_change(make_result("2026-11-20T10:00:00+00:00",
                                              {"recall@10": 0.98}), self.out)
        assert record is not None
        self.assertTrue(record["writes"][0]["ephemeral"])
        self.assertEqual(record["n_persistent_writes"], 0)

    def test_timezone_offsets_compare_correctly(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.98}))
        # 事件是 +08:00 写的（17:30+08 == 09:30Z），窗口按 UTC 的 09:00–10:00 判定
        self.write_event("2026-11-20T17:30:00+08:00", event_id="CHG-20261120-0009")
        record = ml.record_change(make_result("2026-11-20T10:00:00+00:00",
                                              {"recall@10": 0.98}), self.out)
        assert record is not None
        self.assertEqual(record["n_writes"], 1)

    def test_other_benchmark_version_is_not_a_baseline(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.97},
                                   version="0.9.0"))
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        self.assertIsNone(ml.record_change(current, self.out))

    def test_other_kb_is_not_a_baseline(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.97}, kb="demo_kb"))
        current = make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.98})
        self.assertIsNone(ml.record_change(current, self.out))

    def test_failed_run_does_not_write(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.97}))
        self.write_event("2026-11-20T09:30:00+00:00")
        self.assertIsNone(ml.record_change(make_result("2026-11-20T10:00:00+00:00",
                                                       {"recall@10": 0.98}, status="all_failed"),
                                           self.out))

    def test_read_log_newest_first_and_since(self) -> None:
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.90}))
        with mock.patch.object(ml, "_now", side_effect=[
                "2026-11-20T10:00:01+00:00", "2026-11-20T10:00:02+00:00"]):
            first = ml.record_change(make_result("2026-11-20T10:00:00+00:00",
                                                 {"recall@10": 0.91}), self.out)
            second = ml.record_change(make_result("2026-11-20T11:00:00+00:00",
                                                  {"recall@10": 0.92}), self.out)
        rows = ml.read_log("wiki_zh", out_dir=self.out, limit=10)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["at"] > rows[1]["at"], True)
        self.assertEqual({rows[0]["event_id"], rows[1]["event_id"]},
                         {first["event_id"], second["event_id"]})  # type: ignore[index]
        only_new = ml.read_log("wiki_zh", out_dir=self.out, since=rows[1]["at"], limit=10)
        self.assertEqual([r["event_id"] for r in only_new], [rows[0]["event_id"]])

    def test_cli_lists_records_and_reports_absence(self) -> None:
        self.assertEqual(main(["metrics", "--kb", "nope", "--out", str(self.out)]), 2)
        self.write_run(make_result("2026-11-20T09:00:00+00:00", {"recall@10": 0.9}))
        ml.record_change(make_result("2026-11-20T10:00:00+00:00", {"recall@10": 0.91}), self.out)
        self.assertEqual(main(["metrics", "--kb", "wiki_zh", "--out", str(self.out)]), 0)


if __name__ == "__main__":
    unittest.main()
