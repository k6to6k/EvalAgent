"""评测子集：只换题不换语料、指纹不变、可复用、可补测。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openkb_eval.cli.main import main
from openkb_eval.datasets.subset import derive, list_subsets
from openkb_eval.datasets.validator import BenchmarkError, load_benchmark
from openkb_eval.engine.runner import evaluate
from openkb_eval.probes.types import Chunk, RetrieveResult
from openkb_eval.report import snapshot
from tests.unit import agent_fixtures as fx


class _Stub:
    name = "stub"
    base_url = ""
    kb = "tiny"

    def stats(self) -> dict:
        return {}

    def defects(self) -> list:
        return []

    def close(self) -> None:
        return None

    def retrieve(self, question: str, k: int = 10, **kwargs) -> RetrieveResult:
        return RetrieveResult(chunks=[Chunk(doc_id="d0", text="x", chunk_id="c0",
                                            rank=1, score=1.0)], latency_ms=1)


class TestSubset(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bench = load_benchmark(fx.make_benchmark(self.root / "tiny"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_derive_keeps_corpus_fingerprint(self) -> None:
        result = derive(self.bench, ["q0"], self.root / "subsets", reason="补测")
        self.assertFalse(result["reused"])
        subset = load_benchmark(result["path"])
        self.assertEqual(subset.summary()["query_count"], 1)
        self.assertEqual(subset.hashes["corpus.jsonl"], self.bench.hashes["corpus.jsonl"])
        self.assertEqual(subset.manifest["subset"]["of"], "tiny")
        self.assertEqual(subset.manifest["subset"]["qids"], ["q0"])

    def test_derive_is_idempotent(self) -> None:
        first = derive(self.bench, ["q0"], self.root / "subsets")
        second = derive(self.bench, ["q0"], self.root / "subsets")
        self.assertTrue(second["reused"])
        self.assertEqual(first["path"], second["path"])

    def test_unknown_qid_rejected(self) -> None:
        with self.assertRaises(BenchmarkError):
            derive(self.bench, ["q0", "nope"], self.root / "subsets")

    def test_list_subsets(self) -> None:
        derive(self.bench, ["q1"], self.root / "subsets")
        items = list_subsets(self.root / "subsets")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["of"], "tiny")

    def test_run_subset_with_stub_adapter(self) -> None:
        result = derive(self.bench, ["q0"], self.root / "subsets")
        bench = load_benchmark(result["path"])
        run = evaluate(bench, _Stub(), k=5)
        self.assertEqual(run["run"]["status"], "ok")
        self.assertEqual(run["metrics"]["recall@5"]["value"], 1.0)
        self.assertEqual(run["run"]["n_queries"], 1)

    def test_run_subset_cli_exports_snapshot(self) -> None:
        """补测后应生成报告并导出 B:recall@5 快照。"""
        out = self.root / "reports"
        home = self.root / "home"
        with mock.patch("openkb_eval.cli.commands.run.build_adapter", return_value=_Stub()):
            code = main(["run", "subset", str(self.root / "tiny"),
                         "--qids", "q0", "--subset-out", str(self.root / "subs"),
                         "--out", str(out), "--home", str(home),
                         "--label", "stub"])
        self.assertEqual(code, 0)
        rows = snapshot.read("tiny", home=home, limit=0)
        metric_ids = {row["metric_id"] for row in rows}
        self.assertIn("B:recall@5", metric_ids)
        self.assertTrue(all(row["source"] == "bench" for row in rows))


if __name__ == "__main__":
    unittest.main()
