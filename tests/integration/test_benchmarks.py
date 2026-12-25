"""公共基线集：加载 / 指纹 / 指标 / 适用性门 / 报告 / 建库。"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openkb import benchkb, config

from openkb_eval.cli.main import build_parser, main
from openkb_eval.datasets import benchmark as bm
from openkb_eval.probes.types import Chunk, RetrieveResult


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def make_bench(root: Path, *, docs: int = 4) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    corpus = [{"doc_id": f"d{i}", "title": f"T{i}", "text": f"text {i} alpha gamma"}
              for i in range(1, docs + 1)]
    queries = [
        {"query_id": "q1", "question": "alpha", "answerable": True, "type": "fact"},
        {"query_id": "q2", "question": "gamma", "answerable": True, "type": "fact"},
        {"query_id": "q3", "question": "not in corpus", "answerable": False, "type": "fact"},
    ]
    qrels = [
        {"query_id": "q1", "doc_id": "d1", "grade": 2},
        {"query_id": "q2", "doc_id": "d2", "grade": 2},
    ]
    _write_jsonl(root / "corpus.jsonl", corpus)
    _write_jsonl(root / "queries.jsonl", queries)
    _write_jsonl(root / "qrels.jsonl", qrels)
    manifest = {
        "name": root.name,
        "version": "1.0.0",
        "title": "tiny bench",
        "language": "zh",
        "license": "test",
        "doc_count": len(corpus),
        "query_count": len(queries),
        "qrel_count": len(qrels),
        "sha256": {
            "corpus.jsonl": _sha256(root / "corpus.jsonl"),
            "queries.jsonl": _sha256(root / "queries.jsonl"),
            "qrels.jsonl": _sha256(root / "qrels.jsonl"),
        },
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


class FakeAdapter:
    name = "fake"
    base_url = "http://fake"
    kb = "bench_kb"

    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self.mapping = mapping

    def retrieve(self, query: str, *, k: int = 10, **kw) -> RetrieveResult:
        docs = self.mapping.get(query, [])
        return RetrieveResult(chunks=[Chunk(doc_id=d, text="x", rank=i + 1)
                                      for i, d in enumerate(docs[:k])])

    def close(self) -> None:
        return None


class FlakyAdapter(FakeAdapter):
    """对指定问题抛异常，用于验证单题失败不中断整批。"""

    def __init__(self, mapping: dict[str, list[str]], fail_on: set[str]) -> None:
        super().__init__(mapping)
        self.fail_on = fail_on

    def retrieve(self, query: str, *, k: int = 10, **kw) -> RetrieveResult:
        if query in self.fail_on:
            from openkb_eval.core.errors import InvalidArgument

            raise InvalidArgument("模拟单题失败", probe_name="retrieve")
        return super().retrieve(query, k=k, **kw)


class TestMetrics(unittest.TestCase):
    def test_recall(self) -> None:
        self.assertEqual(bm.recall_at_k(["a", "b", "c"], ["a", "c"], 2), 0.5)
        self.assertEqual(bm.recall_at_k(["a", "b", "c"], ["a", "c"], 3), 1.0)
        self.assertEqual(bm.recall_at_k(["b"], ["a"], 10), 0.0)
        self.assertIsNone(bm.recall_at_k(["a"], [], 10))

    def test_recall_dedups_docs(self) -> None:
        self.assertEqual(bm.recall_at_k(["a", "a", "b"], ["a"], 1), 1.0)

    def test_ndcg(self) -> None:
        """口径以组员指标引擎为准：线性增益 gain=grade，分母 log2(rank+1)。"""
        grades = {"a": 2, "b": 1}
        self.assertEqual(bm.ndcg_at_k(["a", "b"], grades, 10), 1.0)
        # a 排第二：DCG = 1 + 2/log2(3)；IDCG = 2 + 1/log2(3)
        log2_3 = 1.5849625007211562
        expected = (1 + 2 / log2_3) / (2 + 1 / log2_3)
        self.assertAlmostEqual(bm.ndcg_at_k(["b", "a"], grades, 10), expected, places=6)

    def test_hit_at_k(self) -> None:
        """MRR 不在组员指标集里（[本仓改动 2026-12-12] 随自研公式一起下线）。"""
        self.assertEqual(bm.hit_at_k(["x", "a"], ["a"], 2), 1.0)
        self.assertEqual(bm.hit_at_k(["x"], ["a"], 2), 0.0)

    def test_bootstrap_ci(self) -> None:
        result = bm.bootstrap_ci([1.0, 0.0, 1.0], n_boot=200, seed=7)
        self.assertLessEqual(result["low"], result["high"])
        self.assertEqual(result["method"], "bootstrap")
        empty = bm.bootstrap_ci([])
        self.assertIsNone(empty["low"])


class TestLoadAndValidate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_bench(Path(self.tmp.name) / "bench")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_summary(self) -> None:
        bench = bm.load_benchmark(self.root)
        self.assertEqual(bench.summary()["doc_count"], 4)
        self.assertEqual(bench.summary()["query_count"], 3)
        self.assertEqual(bench.gold("q1"), {"d1": 2})

    def test_tampered_corpus_rejected(self) -> None:
        with (self.root / "corpus.jsonl").open("a", encoding="utf-8") as f:
            f.write("\n")
        with self.assertRaises(bm.BenchmarkError):
            bm.load_benchmark(self.root)

    def test_duplicate_doc_id_rejected(self) -> None:
        rows = [json.loads(line) for line in (self.root / "corpus.jsonl").read_text(
            encoding="utf-8").splitlines()]
        rows.append(dict(rows[0]))
        _write_jsonl(self.root / "corpus.jsonl", rows)
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        manifest["sha256"]["corpus.jsonl"] = _sha256(self.root / "corpus.jsonl")
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(bm.BenchmarkError):
            bm.load_benchmark(self.root)

    def test_qrel_unknown_doc_rejected(self) -> None:
        _write_jsonl(self.root / "qrels.jsonl", [
            {"query_id": "q1", "doc_id": "nope", "grade": 2},
        ])
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        manifest["sha256"]["qrels.jsonl"] = _sha256(self.root / "qrels.jsonl")
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(bm.BenchmarkError):
            bm.load_benchmark(self.root)

    def test_answerable_without_qrel_rejected(self) -> None:
        _write_jsonl(self.root / "qrels.jsonl", [
            {"query_id": "q1", "doc_id": "d1", "grade": 2},
        ])
        manifest = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        manifest["sha256"]["qrels.jsonl"] = _sha256(self.root / "qrels.jsonl")
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(bm.BenchmarkError):
            bm.load_benchmark(self.root)


class TestEvaluate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_bench(Path(self.tmp.name) / "bench")
        self.bench = bm.load_benchmark(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ok_and_metrics(self) -> None:
        adapter = FakeAdapter({"alpha": ["d1", "d3"], "gamma": ["d2"], "not in corpus": []})
        result = bm.evaluate(self.bench, adapter, k=5)
        self.assertEqual(result["run"]["status"], "ok")
        self.assertEqual(result["run"]["corpus_overlap"], 1.0)
        self.assertEqual(result["metrics"]["recall@5"]["value"], 1.0)
        self.assertEqual(result["metrics"]["ndcg@5"]["value"], 1.0)
        self.assertEqual(result["metrics"]["recall@5"]["n"], 2)
        self.assertEqual(len(result["per_query"]), 3)

    def test_corpus_mismatch(self) -> None:
        adapter = FakeAdapter({"alpha": ["other-1", "other-2"], "gamma": ["other-3"],
                               "not in corpus": []})
        result = bm.evaluate(self.bench, adapter, k=5)
        self.assertEqual(result["run"]["status"], "corpus_mismatch")
        self.assertEqual(result["metrics"], {})
        self.assertIn("拒绝打分", result["run"]["reason"])

    def test_no_results(self) -> None:
        result = bm.evaluate(self.bench, FakeAdapter({}), k=5)
        self.assertEqual(result["run"]["status"], "no_results")

    def test_partial_failure_does_not_abort_batch(self) -> None:
        adapter = FlakyAdapter({"alpha": ["d1"], "not in corpus": []}, fail_on={"gamma"})
        result = bm.evaluate(self.bench, adapter, k=5, max_failure_rate=0.5)
        run = result["run"]
        self.assertEqual(run["status"], "partial")
        self.assertEqual((run["n_ok"], run["n_failed"]), (2, 1))
        self.assertEqual(run["failure_rate"], 0.3333)
        self.assertTrue(run["usable"])
        self.assertEqual(result["failures"][0]["code"], 1002)
        self.assertEqual(result["metrics"]["recall@5"]["n"], 1)

    def test_high_failure_rate_is_unusable(self) -> None:
        adapter = FlakyAdapter({"alpha": ["d1"], "not in corpus": []}, fail_on={"gamma"})
        result = bm.evaluate(self.bench, adapter, k=5)  # 默认阈值 20%
        self.assertEqual(result["run"]["status"], "partial")
        self.assertFalse(result["run"]["usable"])

    def test_all_failed_has_no_metrics(self) -> None:
        adapter = FlakyAdapter({}, fail_on={"alpha", "gamma", "not in corpus"})
        result = bm.evaluate(self.bench, adapter, k=5)
        self.assertEqual(result["run"]["status"], "all_failed")
        self.assertFalse(result["run"]["usable"])
        self.assertEqual(result["metrics"], {})
        self.assertEqual(len(result["failures"]), 3)

    def test_limit(self) -> None:
        adapter = FakeAdapter({"alpha": ["d1"], "gamma": ["d2"], "not in corpus": []})
        result = bm.evaluate(self.bench, adapter, k=5, limit=1)
        self.assertEqual(result["run"]["n_queries"], 1)

    def test_workers_do_not_change_metrics(self) -> None:
        """并发只影响墙钟时间：指标、区间与逐题顺序必须和串行一致。"""
        docs = {"alpha": ["d1", "d3"], "gamma": ["d2"], "not in corpus": []}
        serial = bm.evaluate(self.bench, FakeAdapter(docs), k=5, workers=1)
        parallel = bm.evaluate(self.bench, FakeAdapter(docs), k=5, workers=4)
        self.assertEqual(serial["metrics"], parallel["metrics"])
        self.assertEqual([r["query_id"] for r in serial["per_query"]],
                         [r["query_id"] for r in parallel["per_query"]])
        self.assertEqual(parallel["run"]["status"], "ok")

    def test_report_written(self) -> None:
        adapter = FakeAdapter({"alpha": ["d1"], "gamma": ["d2"], "not in corpus": []})
        result = bm.evaluate(self.bench, adapter, k=5)
        paths = bm.write_report(result, Path(self.tmp.name) / "out", label="fake-dense")
        self.assertTrue(Path(paths["json"]).is_file())
        text = Path(paths["md"]).read_text(encoding="utf-8")
        self.assertIn("公共基线集结果", text)
        self.assertIn("recall@5", text)
        self.assertIn("fake-dense", text)

    def test_bench_command_is_offline(self) -> None:
        """bench 子命令已于 2026-12-07 下线（公共基线集数据移出仓库）。

        这里反向断言：CLI 必须**不**暴露 bench，避免有人手滑把注册行恢复回来、
        而数据还不在仓库里，导致命令一跑就报找不到基线集。
        底层模块 cli/commands/bench.py 仍保留，需要恢复时改 cli/main.py 一行。
        """
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                main(["bench", "validate", str(self.root)])

        parser = build_parser()
        action = next(a for a in parser._actions if a.dest == "command")
        self.assertNotIn("bench", action.choices or {})


class TestBuildKb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_bench(Path(self.tmp.name) / "bench")
        self.kb_dir = Path(self.tmp.name) / "kb"
        self.patch = mock.patch.object(config, "KB_DIR", self.kb_dir)
        self.patch.start()

    def tearDown(self) -> None:
        from openkb import kbstore
        kbstore.forget()
        self.patch.stop()
        self.tmp.cleanup()

    def test_build_from_benchmark(self) -> None:
        summary = benchkb.build_from_benchmark(self.root, "bench_kb", encode=False)
        self.assertEqual(summary["n_docs"], 4)
        self.assertGreater(summary["n_chunks"], 0)
        meta = json.loads((self.kb_dir / "bench_kb" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["benchmark"]["name"], "bench")
        self.assertTrue(meta["benchmark"]["corpus_sha256"])

    def test_corpus_tamper_rejected(self) -> None:
        with (self.root / "corpus.jsonl").open("a", encoding="utf-8") as f:
            f.write("\n")
        with self.assertRaises(ValueError):
            benchkb.build_from_benchmark(self.root, "bad_kb", encode=False)

    def test_rebuild_drops_stale_vectors(self) -> None:
        benchkb.build_from_benchmark(self.root, "bench_kb", encode=False)
        stale = self.kb_dir / "bench_kb" / "vectors.npy"
        stale.write_bytes(b"stale")
        benchkb.build_from_benchmark(self.root, "bench_kb", overwrite=True, encode=False)
        self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
