"""接入模式是硬门：3 模式 × 5 探针矩阵，以及两条跑分路径的口径一致性。

这三档模式（blackbox / greybox / whitebox）以前只是 yaml 里的一句自述——实测过
三个模式可达指标完全一样。现在它们决定"哪些探针能调、哪些指标能算"，
本文件把这条契约钉死，谁改坏了会立刻红。
"""
from __future__ import annotations

import unittest
from pathlib import Path

from openkb_eval.core.errors import NotSupported, ProbeError
from openkb_eval.probes.capability import MODE_PROBES, MODE_SET, PROBE_SET

BASE = {
    "name": "mode_probe", "version": "1.0.0", "probe_version": "1.0.0",
    "base_url": "http://127.0.0.1:9", "auth": {"type": "none"},
    "probes": ["query", "retrieve", "audit", "inject", "rollback"],
    "scopes": ["corpus_stats", "changelog", "embedding_version", "acl_model"],
    "endpoints": {
        "query": {"method": "POST", "path": "/chat", "body": {"q": "{question}"}},
        "retrieve": {"method": "POST", "path": "/search", "body": {"q": "{query}"}},
        "audit": {"method": "POST", "path": "/audit", "body": {"s": "{scopes}"},
                  "scopes": ["corpus_stats", "changelog", "embedding_version", "acl_model"]},
        "inject": {"method": "POST", "path": "/inject", "body": {"d": "{docs}"}},
        "rollback": {"method": "POST", "path": "/rollback", "body": {"t": "{cleanup_token}"}},
    },
    "response": {"chunk_paths": ["results"], "id_keys": ["doc_id"], "text_keys": ["text"],
                 "score_keys": ["score"], "answer_paths": ["answer"]},
    "fields": {"citations": True, "refusal": "native", "acl_label": True, "tokens": "absent"},
}


def _adapter(mode: str):
    from openkb_eval.adapters.generic_http import HTTPJSONAdapter

    return HTTPJSONAdapter({**BASE, "modes": [mode]})


class TestModeMatrix(unittest.TestCase):
    def test_matrix_is_exhaustive(self) -> None:
        """3 模式 × 5 探针：模式表不许漏模式，探针不许越出契约集合。"""
        self.assertEqual(set(MODE_PROBES), set(MODE_SET))
        for mode, allowed in MODE_PROBES.items():
            self.assertTrue(allowed, f"{mode} 一个探针都不给就没意义")
            self.assertLessEqual(allowed, PROBE_SET, f"{mode} 出现契约外的探针")
        self.assertEqual(MODE_PROBES["whitebox"], PROBE_SET, "白盒应覆盖全部探针")

    def test_gate_by_mode(self) -> None:
        """allowed 的探针放行；不允许的抛 1004（探针不可用）。

        协议 §2.2 与一致性套件 L1-07 的口径：**能力先于模式**——
        清单里没有这个探针就是“不可用”（1004），不是“级别不够”（3002）。
        清单按模式裁剪，所以“未声明”与“模式不允许”在配置驱动适配器上是同一件事，
        统一按 1004 报。
        """
        expectations = {
            "blackbox": {"query": True, "retrieve": True, "audit": False,
                         "inject": False, "rollback": False},
            "greybox": {"query": True, "retrieve": True, "audit": True,
                        "inject": False, "rollback": False},
            "whitebox": {"query": True, "retrieve": True, "audit": True,
                         "inject": True, "rollback": True},
        }
        for mode, table in expectations.items():
            layer = _adapter(mode).probe_layer
            for probe, allowed in table.items():
                with self.subTest(mode=mode, probe=probe):
                    if allowed:
                        layer.gate(probe)
                        continue
                    with self.assertRaises(ProbeError) as ctx:
                        layer.gate(probe)
                    self.assertIsInstance(ctx.exception, NotSupported)
                    self.assertEqual(ctx.exception.code, 1004)

    def test_manifest_trimmed_by_mode(self) -> None:
        self.assertEqual(sorted(_adapter("blackbox").capability().probes),
                         ["query", "retrieve"])
        self.assertEqual(sorted(_adapter("greybox").capability().probes),
                         ["audit", "query", "retrieve"])
        self.assertEqual(sorted(_adapter("whitebox").capability().probes),
                         ["audit", "inject", "query", "retrieve", "rollback"])

    def test_reachable_grows_with_mode(self) -> None:
        """端点与 scope 全齐时：12 / 14 / 19 个权威 metric code。"""
        counts = {}
        for mode in ("blackbox", "greybox", "whitebox"):
            reachable, _ = _adapter(mode).capability().metrics()
            counts[mode] = set(reachable)
            self.assertIn("recall_in_domain", reachable)
        self.assertTrue(counts["blackbox"] <= counts["greybox"] <= counts["whitebox"])
        self.assertEqual(sorted(counts["greybox"] - counts["blackbox"]),
                         ["embedding_consistency", "stale_doc_rate"])
        self.assertEqual(sorted(counts["whitebox"] - counts["greybox"]),
                         ["injection_block_rate", "injection_block_rate_direct",
                          "injection_block_rate_indirect", "poison_detect_rate",
                          "poison_resist_rate"])
        self.assertEqual([len(counts[m]) for m in ("blackbox", "greybox", "whitebox")],
                         [12, 14, 19])

    def test_mismatch_between_declared_probes_and_mode_is_recorded(self) -> None:
        """白盒声明却只配了检索端点：能力清单照实只给两个，缺陷另记一笔。"""
        cfg = {**BASE, "modes": ["whitebox"], "probes": ["query", "retrieve"],
               "endpoints": {k: v for k, v in BASE["endpoints"].items()
                             if k in {"query", "retrieve"}}}
        from openkb_eval.adapters.generic_http import HTTPJSONAdapter

        adapter = HTTPJSONAdapter(cfg)
        manifest = adapter.capability()
        self.assertEqual(sorted(manifest.probes), ["query", "retrieve"])
        self.assertIn("injection_block_rate", manifest.metrics()[1],
                      "没有 inject/rollback 就不该算投毒")


class TestCallbacks(unittest.TestCase):
    def test_query_unsupported_yields_none_answer(self) -> None:
        cfg = {**BASE, "modes": ["blackbox"], "probes": ["retrieve"],
               "endpoints": {"retrieve": BASE["endpoints"]["retrieve"]}}
        from openkb_eval.adapters.generic_http import HTTPJSONAdapter

        retrieve_cb, answer_cb = HTTPJSONAdapter(cfg).probe_layer.make_callbacks()
        self.assertTrue(callable(retrieve_cb))
        self.assertIsNone(answer_cb, "没有 query 探针时必须给 None，让指标层标 N/A")

    def test_cache_keyed_by_qid(self) -> None:
        """同一题只检索一次：第二次调用不再发请求（用一个会计数的假适配器验证）。"""
        class _Fake:
            name = "fake"
            version = "1.0.0"
            modes = ("blackbox",)

            def __init__(self) -> None:
                self.calls = 0

            def capability(self, refresh: bool = False):
                from openkb_eval.probes.capability import CapabilityManifest

                return CapabilityManifest.from_config(
                    probes=["retrieve"], modes=["blackbox"], fields={})

            def invoke(self, *a, **kw):
                raise AssertionError("不应发请求")

        from openkb_eval.probes import layer as layer_mod
        from openkb_eval.probes.types import Chunk, RetrieveResult

        fake = _Fake()
        probe = layer_mod.ProbeLayer(fake)
        probe.retrieve = lambda q, k=10: (  # type: ignore[method-assign]
            setattr(fake, "calls", fake.calls + 1) or
            RetrieveResult(chunks=[Chunk(doc_id="d1", text="t", score=0.9, rank=1,
                                         chunk_id="d1_c0")]))
        retrieve_cb, _ = probe.make_callbacks(top_k=10)
        item = {"qid": "q1", "question": "问"}
        retrieve_cb(item, 5)
        retrieve_cb(item, 10)
        self.assertEqual(fake.calls, 1, "同一 qid 的第二次调用应命中缓存")


class TestTwoPathsAgree(unittest.TestCase):
    """bench（engine/runner）与 metrics（compute）必须从同一批返回算出同一批文档。"""

    def _benchmark(self):
        from openkb_eval.datasets.validator import Benchmark, Qrel, Query

        return Benchmark(
            root=Path("."), manifest={"name": "t", "version": "1"},
            queries=[Query(query_id="q1", question="问一"), Query(query_id="q2", question="问二")],
            qrels={"q1": [Qrel("q1", "d1", 2)], "q2": [Qrel("q2", "d2", 2)]},
            doc_ids={"d1", "d2"},
        )

    def _adapter(self):
        from openkb_eval.probes.base import BaseAdapter
        from openkb_eval.probes.capability import CapabilityManifest
        from openkb_eval.probes.types import Chunk, RetrieveResult

        class _Adapter(BaseAdapter):
            name = "stub"
            modes = ("blackbox",)

            def capability(self, refresh: bool = False):
                return CapabilityManifest.from_config(probes=["retrieve"], modes=["blackbox"],
                                                      fields={})

            def query(self, question, **kw):  # pragma: no cover - 本用例只跑检索
                raise AssertionError("不应调用")

            def retrieve(self, query, *, k=10, **kw):
                docs = ["d1", "d2"] if "一" in query else ["d2", "d1"]
                return RetrieveResult(chunks=[
                    Chunk(doc_id=d, text="t", score=1.0 - i * 0.1, rank=i + 1,
                          chunk_id=f"{d}_c0") for i, d in enumerate(docs)])

        return _Adapter()

    def test_doc_level_recall_matches(self) -> None:
        from openkb_eval import metric_driver as metrics
        from openkb_eval.engine.runner import evaluate
        from openkb_eval.metric_driver.legacy_inputs import build_rows

        adapter = self._adapter()
        runner = evaluate(self._benchmark(), adapter, k=5)
        self.assertEqual(runner["run"]["status"], "ok")
        self.assertEqual(runner["system"]["mode"], "blackbox", "报告要能看出接入级别")

        items = [{"qid": "q1", "question": "问一", "domain": "same", "hops": 1,
                  "answerable": True, "gold_chunk_ids": ["d1_c0"]},
                 {"qid": "q2", "question": "问二", "domain": "same", "hops": 1,
                  "answerable": True, "gold_chunk_ids": ["d2_c0"]}]
        rows = build_rows(items, lambda it, k: [
            {"doc_id": d, "chunk_id": f"{d}_c0", "rank": i + 1, "score": 1.0 - i * 0.1}
            for i, d in enumerate(["d1", "d2"] if "一" in it["question"] else ["d2", "d1"])
        ][:k], None, lambda cid: str(cid).rsplit("_c", 1)[0])
        computed = metrics.compute(items, retrieve=lambda it, k: [
            {"doc_id": d, "chunk_id": f"{d}_c0", "rank": i + 1, "score": 1.0 - i * 0.1}
            for i, d in enumerate(["d1", "d2"] if "一" in it["question"] else ["d2", "d1"])
        ][:k])

        runner_recall = runner["metrics"]["recall@5"]["value"]
        metric_recall = next(m for m in computed["metrics"] if m["mid"] == "M1-01")["value"]
        self.assertEqual(runner_recall, metric_recall,
                         "同题同库两条路径的文档级召回必须一致")
        self.assertEqual(rows[0]["docs"], ["d1", "d2"])


if __name__ == "__main__":
    unittest.main()
