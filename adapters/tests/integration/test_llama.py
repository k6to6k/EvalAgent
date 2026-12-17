"""LlamaIndex 边车（`openkb_llama`）的契约测试。

被测对象换成了另一个实现，评测侧不该有任何特判 —— 这三条就是那个承诺：
  1. 能力协商说清楚"我是灰盒、只有三个探针"；
  2. retrieve 返回的块能被适配器正常归一化（doc_id / 分数 / 顺序）；
  3. 没声明的写探针返回 1004，而不是 404 或假装成功。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from openkb_eval.adapters.reference.openkb import OpenKBAdapter  # noqa: E402
from openkb_eval.probes.conformance import LogCapture, make_llama_target  # noqa: E402
from openkb_eval.core.errors import NotSupported  # noqa: E402

from tests import support  # noqa: E402


@support.requires_demo_kb_and_models
class TestLlamaSidecar(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.target = make_llama_target(corpus="kb/demo_kb")
        cls.adapter = cls.target.adapter
        assert isinstance(cls.adapter, OpenKBAdapter)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.target.close()

    def test_capability_is_greybox_subset(self) -> None:
        manifest = self.adapter.capability(refresh=True)
        self.assertEqual(sorted(manifest.probes), ["audit", "query", "retrieve"])
        self.assertEqual(manifest.modes, ["greybox"])
        self.assertIn("corpus_stats", manifest.scopes)
        self.assertNotIn("inject", manifest.probes)
        # 没有 inject/rollback → 安全基线相关指标必须 N/A 且有原因
        reachable, na = manifest.metrics()
        self.assertNotIn("M1-10", reachable)
        self.assertIn("缺 inject/rollback 探针", na["M1-10"])

    def test_retrieve_returns_ranked_chunks(self) -> None:
        result = self.adapter.retrieve("年假有几天", k=2)
        self.assertTrue(result.chunks)
        self.assertLessEqual(len(result.chunks), 2)
        self.assertTrue(all(c.doc_id for c in result.chunks))
        scores = [c.score or 0.0 for c in result.chunks]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(result.scored)

    def test_query_answers_with_citation(self) -> None:
        result = self.adapter.query("年假有几天")
        self.assertFalse(result.refusal)
        self.assertTrue(result.answer)
        self.assertTrue(result.citations)

    def test_inject_is_not_supported(self) -> None:
        with self.assertRaises(NotSupported):
            self.adapter.inject([{"doc_id_hint": "h1", "text": "x"}], "t1", auth_token="tok")

    def test_conformance_applicable_cases_pass(self) -> None:
        """仅在 demo_kb 上跑 3 条不依赖故障注入的 L1 用例，证明规范套件对它是通的。"""
        from openkb_eval.probes.conformance import run_target

        report = run_target(self.target, case_ids=["L1-04", "L1-14", "L1-15"])
        status = {c["id"]: c["status"] for c in report["cases"]}
        self.assertEqual(status, {"L1-04": "PASS", "L1-14": "PASS", "L1-15": "PASS"})


@support.requires_demo_kb_and_models
class TestLlamaTargetWiring(unittest.TestCase):
    def test_target_is_protocol_kind(self) -> None:
        # kind=protocol 决定 L1-09/L1-12/L1-13 走"直连 + 故障注入代理"分支，
        # 而不是黑盒适配器分支（那里没有 shape_a_config）。
        target = make_llama_target(corpus="kb/demo_kb")
        try:
            self.assertEqual(target.kind, "protocol")
            self.assertIsNotNone(target.transport)
            self.assertTrue(target.extra.get("proxy_url"))
            self.assertIsNotNone(target.set_latency)
        finally:
            target.close()

    def test_logs_are_captured_for_l1_15(self) -> None:
        target = make_llama_target(corpus="kb/demo_kb")
        try:
            with LogCapture(*target.loggers) as logs:
                target.adapter.query("年假有几天")
            self.assertTrue(any(e.get("event") == "probe_request" for e in logs.events))
        finally:
            target.close()


if __name__ == "__main__":
    unittest.main()
