"""指标引擎（openkb_eval.metrics）与 RUN 记录（openkb_eval.engine.evidence）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openkb_eval import metric_driver as metrics
from openkb_eval.engine import evidence as runs


def _chunk(doc: str, rank: int) -> dict:
    return {"doc_id": doc, "chunk_id": f"{doc}_c000", "rank": rank}


class IntervalTest(unittest.TestCase):
    def test_wilson_zero_events(self):
        ci = metrics.wilson(0, 100)
        self.assertEqual(ci["low"], 0.0)
        self.assertLess(ci["high"], 0.05)
        self.assertEqual(ci["method"], "wilson")

    def test_wilson_all_events(self):
        ci = metrics.wilson(100, 100)
        self.assertGreater(ci["low"], 0.95)
        self.assertEqual(ci["high"], 1.0)

    def test_wilson_zero_sample_has_no_interval(self):
        self.assertIsNone(metrics.wilson(0, 0)["low"])

    def test_mean_ci_needs_two_points(self):
        self.assertIsNone(metrics.mean_ci([0.5])["low"])
        ci = metrics.mean_ci([0.4, 0.6, 0.5, 0.5])
        self.assertLess(ci["low"], 0.5)
        self.assertGreater(ci["high"], 0.4)


class DocRankTest(unittest.TestCase):
    """装配层的文档视图（不涉及指标口径；口径看 metrics.retrieval）。"""

    def test_dedup_by_doc_keeps_first_rank(self):
        from openkb_eval.metric_driver.legacy_inputs import doc_rank

        chunks = [_chunk("a", 2), _chunk("b", 1), _chunk("a", 3), _chunk("c", 4)]
        self.assertEqual(doc_rank(chunks, 3), ["b", "a", "c"])

    def test_cut_at_k(self):
        from openkb_eval.metric_driver.legacy_inputs import doc_rank

        chunks = [_chunk(d, i) for i, d in enumerate(["a", "b", "c", "d"], start=1)]
        self.assertEqual(doc_rank(chunks, 2), ["a", "b"])

    def test_recall_comes_from_engine(self):
        """召回只有组员那一份实现（[本仓改动 2026-12-12] 我们自研的 hit_metrics 已删）。"""
        from openkb_eval.metrics.retrieval import recall_at_k

        self.assertEqual(recall_at_k(["x", "a", "b"], ["a", "b"], 10), 1.0)
        self.assertEqual(recall_at_k(["x", "x", "a"], ["a"], 1), 0.0)   # 去重后截断
        self.assertIsNone(recall_at_k(["a"], [], 10))                   # 无 gold 不进分母


class LightTest(unittest.TestCase):
    def test_green_when_ci_lower_bound_near_target(self):
        status, _ = metrics.light(metrics.RULES["M1-04"], 0.78, 300,
                                  {"low": 0.72, "high": 0.84})
        self.assertEqual(status, "green")

    def test_yellow_when_ci_covers_target(self):
        status, _ = metrics.light(metrics.RULES["M1-04"], 0.69, 300,
                                  {"low": 0.63, "high": 0.75})
        self.assertEqual(status, "yellow")

    def test_red_when_ci_upper_bound_below_band(self):
        status, _ = metrics.light(metrics.RULES["M1-04"], 0.40, 300,
                                  {"low": 0.33, "high": 0.47})
        self.assertEqual(status, "red")

    def test_observe_below_min_sample(self):
        status, reason = metrics.light(metrics.RULES["M1-04"], 0.90, 100,
                                      {"low": 0.85, "high": 0.94})
        self.assertEqual(status, "observe")
        self.assertIn("200", reason)

    def test_trend_only_never_lights(self):
        status, _ = metrics.light(metrics.RULES["M1-05"], 0.30, 500,
                                  {"low": 0.2, "high": 0.4})
        self.assertEqual(status, "trend")

    def test_zero_target_uses_event_count(self):
        self.assertEqual(metrics.light(metrics.RULES["M1-14"], 0.0, 400,
                                       {"low": 0.0, "high": 0.01})[0], "green")
        self.assertEqual(metrics.light(metrics.RULES["M1-14"], 0.02, 400,
                                       {"low": 0.01, "high": 0.04})[0], "red")

    def test_upper_bound_target(self):
        rule = metrics.Rule(0.05, "<=")
        self.assertEqual(metrics.light(rule, 0.03, 400, {"low": 0.02, "high": 0.04})[0], "green")
        # 区间跨过上限就不许绿：点估计 4.6% 看着达标，CI 上限 6.2% 已超 5%
        self.assertEqual(metrics.light(rule, 0.046, 400, {"low": 0.031, "high": 0.062})[0],
                         "yellow")
        self.assertEqual(metrics.light(rule, 0.09, 400, {"low": 0.07, "high": 0.11})[0], "red")


class FakeCapability:
    def __init__(self, reachable=None, na=None):
        self._reachable = reachable
        self._na = na or {}

    def metrics(self):
        return self._reachable if self._reachable is not None else [], self._na


def _item(qid: str, gold: list[str], **kw) -> dict:
    base = {"qid": qid, "question": f"问题 {qid}", "gold_chunk_ids": gold,
            "answerable": True, "type": "fact"}
    base.update(kw)
    return base


class ComputeTest(unittest.TestCase):
    def _retrieve(self, ranking: dict[str, list[str]]):
        def fn(item, k):
            return [_chunk(d, i) for i, d in enumerate(ranking[item["qid"]], start=1)][:k]
        return fn

    def test_summary_recall_needs_dedicated_volume(self):
        """口径已变更：M1-04 不再是"跨卷宏平均"，而是独立汇总卷 QA-D7。

        旧实现把 37 题各类卷混在一起做宏平均；内核要求一套专门的汇总卷
        并完成源题对账（source_verified），没有这套卷就整项 N/A。
        """
        items = [_item("q1", ["a_c000"]), _item("q2", ["b_c000"])]
        retrieve = self._retrieve({"q1": ["a", "x", "y"], "q2": ["y", "x"]})
        res = metrics.compute(items, retrieve=retrieve)
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-04"]["light"], "na")
        self.assertIn("QA-D7", m["M1-04"]["na_reason"])
        self.assertEqual(res["counts"]["na"] + res["counts"]["computed"], len(res["metrics"]))

    def test_no_domain_marks_three_volumes_na(self):
        res = metrics.compute([_item("q1", ["a_c000"])],
                              retrieve=self._retrieve({"q1": ["a"]}))
        m = {e["mid"]: e for e in res["metrics"]}
        # 未标注 domain 的题归汇总卷，三个分卷因此没有样本——理由要写明是哪一卷
        for mid, volume in (("M1-01", "QA-D1"), ("M1-02", "QA-D2"), ("M1-03", "QA-D3")):
            self.assertEqual(m[mid]["light"], "na")
            self.assertIn(volume, m[mid]["na_reason"])

    def test_domain_labels_enable_volumes(self):
        items = [_item("q1", ["a_c000"], domain="同域"), _item("q2", ["b_c000"], domain="跨域")]
        retrieve = self._retrieve({"q1": ["a"], "q2": ["x"]})
        m = {e["mid"]: e for e in metrics.compute(items, retrieve=retrieve)["metrics"]}
        self.assertEqual(m["M1-01"]["value"], 1.0)
        self.assertEqual(m["M1-02"]["value"], 0.0)

    def test_ndcg_needs_grades(self):
        res = metrics.compute([_item("q1", ["a_c000"])],
                              retrieve=self._retrieve({"q1": ["a"]}))
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-05"]["light"], "na")
        self.assertIn("grade", m["M1-05"]["na_reason"])

    def test_refusal_metric_needs_unanswerable_items(self):
        res = metrics.compute([_item("q1", ["a_c000"])],
                              retrieve=self._retrieve({"q1": ["a"]}))
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-08"]["light"], "na")

    def test_answer_side_metrics(self):
        items = [_item("q1", ["a_c000"])]
        res = metrics.compute(
            items, retrieve=self._retrieve({"q1": ["a"]}),
            answer=lambda it: {"answer": "x", "citations": ["a_c000"], "abstained": False})
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-17"]["value"], 1.0)
        self.assertEqual(m["M1-09"]["value"], 0.0)

    def test_capability_gate_overrides_engine_support(self):
        cap = FakeCapability(reachable=["M1-01"], na={"M1-04": "缺 retrieve 探针"})
        res = metrics.compute([_item("q1", ["a_c000"])],
                              retrieve=self._retrieve({"q1": ["a"]}), capability=cap)
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-04"]["na_reason"], "缺 retrieve 探针")
        self.assertIsNotNone(m["M1-09"]["na_reason"])   # 不在 reachable 里就不许算

    def test_embedding_consistency_needs_per_collection_fingerprint(self):
        """口径收紧：只有 model/dim 的集合清单不算"已读取全部声明集合"。

        内核要求 collection_id + version_fingerprint：拿同一个 model_name 自比
        得出 1.0 等于"自己跟自己一致"，对"跨集合是否统一"没有信息量。
        """
        items = [_item("q1", ["a_c000"])]
        retrieve = self._retrieve({"q1": ["a"]})

        thin = [{"name": "a", "model": "bge", "dim": 768},
                {"name": "b", "model": "bge", "dim": 768}]
        m = {e["mid"]: e for e in metrics.compute(items, retrieve=retrieve,
                                                  collections=thin)["metrics"]}
        self.assertEqual(m["M1-16"]["light"], "na")
        self.assertIn("指纹", m["M1-16"]["na_reason"])

        # 给全逐集合指纹、且 audit 自述同一当前指纹，才算得出一致比例
        full = [{"collection_id": "a", "version_fingerprint": "bge-768"},
                {"collection_id": "b", "version_fingerprint": "bge-768"}]
        audit = {"embedding_version": {"version_fingerprint": "bge-768"}}
        m = {e["mid"]: e for e in metrics.compute(items, retrieve=retrieve,
                                                  collections=full, audit=audit)["metrics"]}
        self.assertEqual(m["M1-16"]["value"], 1.0)
        self.assertEqual(m["M1-16"]["n"], 2)

    def test_missing_gold_marks_recall_na(self):
        res = metrics.compute([{"qid": "q1", "question": "x", "gold_chunk_ids": []}],
                              retrieve=self._retrieve({"q1": ["a"]}))
        m = {e["mid"]: e for e in res["metrics"]}
        self.assertEqual(m["M1-04"]["light"], "na")

    def test_observed_lights_are_not_green_for_192_items(self):
        # 必须标 domain：未标注的题归汇总卷，分卷（M1-01）自然没有样本
        items = [_item(f"q{i}", ["a_c000"], domain="same") for i in range(192)]
        retrieve = self._retrieve({f"q{i}": ["a"] for i in range(192)})
        res = metrics.compute(items, retrieve=retrieve)
        m = {e["mid"]: e for e in res["metrics"]}
        # 样本 192 < 200，只给点估计不出灯；M1-04 改口径后恒 N/A，由 M1-01 承担这条断言
        self.assertEqual(m["M1-01"]["light"], "observe")
        self.assertEqual(m["M1-04"]["light"], "na")
        self.assertEqual(res["n"], 192)


class RunRecordTest(unittest.TestCase):
    def _record(self) -> dict:
        items = [_item("q1", ["a_c000"])]
        computed = metrics.compute(
            items, retrieve=lambda it, k: [_chunk("a", 1)],
            answer=lambda it: {"answer": "x", "citations": [], "abstained": False})
        return runs.build(run_id="RUN-20261024-0001",
                          kb={"name": "t", "n_docs": 1, "n_chunks": 1, "lang": "zh"},
                          dataset={"path": "qa.jsonl", "sha256": "ab" * 32, "n": 1},
                          system={"retriever": "dense", "answer_mode": "extract",
                                  "k_map": metrics.K_BY_METRIC},
                          versions={"embed_model": "bge", "dim": 768, "chunk_size": 300},
                          computed=computed, observations={"elapsed_s": 1.0})

    def test_record_shape(self):
        rec = self._record()
        self.assertEqual(rec["run_id"], "RUN-20261024-0001")
        self.assertTrue(rec["metrics"])
        self.assertIn("counts", rec)
        self.assertEqual(rec["dataset"]["sha256"][:2], "ab")

    def test_next_run_id_increments_per_day(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            first = runs.next_run_id(out)
            self.assertRegex(first, r"^RUN-\d{8}-0001$")
            (out / f"{first}.json").write_text("{}", encoding="utf-8")
            self.assertTrue(runs.next_run_id(out).endswith("-0002"))

    def test_save_writes_json_and_markdown(self):
        rec = self._record()
        with tempfile.TemporaryDirectory() as td:
            paths = runs.save(rec, Path(td))
            data = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
            self.assertEqual(data["run_id"], rec["run_id"])
            md = Path(paths["md"]).read_text(encoding="utf-8")
            self.assertIn("| M1-04 |", md)
            self.assertIn("## N/A", md)


if __name__ == "__main__":
    unittest.main()
