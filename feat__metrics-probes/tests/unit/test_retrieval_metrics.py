"""手算回归与输入边界；可由 pytest 或标准库 unittest 执行。"""

from __future__ import annotations

import math
import random
import unittest
from dataclasses import replace

from openkb_eval.metrics.inputs import RetrievalSample
from openkb_eval.metrics.retrieval import (
    compute_acl_violation,
    compute_ndcg,
    compute_recall,
)
from openkb_eval.metrics.stats import bootstrap_mean_interval, wilson_interval
from openkb_eval.probes.types import Chunk, RetrieveResult


def sample(
    docs: tuple[str, ...] = ("a",),
    gold: tuple[str, ...] = ("a", "b"),
    *,
    case_id: str = "q1",
    dataset_id: str = "QA-D1",
    k: int = 5,
) -> RetrievalSample:
    return RetrievalSample(
        case_id=case_id,
        dataset_id=dataset_id,
        track="PRIVATE",
        gold_doc_ids=gold,
        relevance_grades=dict.fromkeys(gold, 3),
        response=RetrieveResult(chunks=[Chunk(d, "", 0.0) for d in docs]),
        evaluation_k=k,
    )


class RecallTests(unittest.TestCase):
    def test_macro_average_is_not_pooled_hits(self) -> None:
        result = compute_recall([sample(), sample(gold=("a",), case_id="q2")], "QA-D1")
        self.assertEqual(result.value, 0.75)  # (1/2 + 1/1)/2，不能算成 2/3
        self.assertEqual(result.metric_code, "recall_in_domain")
        self.assertEqual(result.sample_size, 2)
        self.assertFalse(result.detail["reportable"])
        self.assertIsNone(result.status_light)

    def test_deduplicate_before_top_k_and_ignore_chunk_scores(self) -> None:
        s = sample(("x", "x", "y", "z", "w", "a", "b"))
        # 去重后 a 排第 5、b 排第 6；切片级截断会错误地把 a 排除。
        result = compute_recall([s], "QA-D1")
        self.assertEqual(result.value, 0.5)
        for i, chunk in enumerate(s.response.chunks):
            chunk.chunk_id = f"arbitrary-{i}"
            chunk.score = i * 100
        self.assertEqual(compute_recall([s], "QA-D1").value, 0.5)

    def test_cross_domain_separate_code(self) -> None:
        result = compute_recall([sample(dataset_id="QA-D2")], "QA-D2")
        self.assertEqual(result.metric_code, "recall_cross_domain")
        self.assertEqual(result.value, 0.5)

    def test_multihop_gold_chain_does_not_impose_retrieval_order(self) -> None:
        s = replace(
            sample(("b", "a"), dataset_id="QA-D3", k=10), hop_count=2, gold_chain_verified=True
        )
        result = compute_recall([s], "QA-D3")
        self.assertEqual(result.value, 1)
        self.assertEqual(result.metric_code, "recall_multi_hop")

    def test_multihop_requires_verified_chain_and_correct_k(self) -> None:
        s = sample(dataset_id="QA-D3", k=10)
        for invalid in (s, replace(s, hop_count=3, gold_chain_verified=True)):
            with self.subTest(invalid=invalid):
                self.assertIsNone(compute_recall([invalid], "QA-D3").value)
        valid = replace(s, hop_count=3, gold_chain_verified=True, evaluation_k=20)
        self.assertEqual(compute_recall([valid], "QA-D3").value, 0.5)

    def test_summary_requires_source_validation_and_discloses_k(self) -> None:
        s = sample(dataset_id="QA-D7")
        self.assertIsNone(compute_recall([s], "QA-D7").value)
        s = replace(s, source_verified=True)
        result = compute_recall([s, replace(s, case_id="q2", evaluation_k=20)], "QA-D7")
        self.assertEqual(result.metric_code, "recall_summary")
        self.assertEqual(result.detail["k_distribution"], {5: 1, 20: 1})

    def test_empty_successful_response_is_zero_not_na(self) -> None:
        self.assertEqual(compute_recall([sample(())], "QA-D1").value, 0)

    def test_invalid_gold_is_excluded_not_a_failed_retrieval(self) -> None:
        s = sample()
        bad = replace(s, case_id="bad", relevance_grades={"a": 3})
        result = compute_recall([s, bad], "QA-D1")
        self.assertEqual(result.value, 0.5)
        self.assertEqual(result.sample_size, 1)
        self.assertEqual(result.detail["excluded_count"], 1)
        self.assertIn("na_reason", result.detail["cases"][1])
        for invalid in (
            sample(gold=()),
            replace(s, relevance_grades={"a": 1, "b": 3}),
            sample(gold=("a", "a")),
            sample(gold=("",)),
        ):
            self.assertIsNone(compute_recall([invalid], "QA-D1").value)

    def test_missing_document_id_is_not_counted_as_a_miss(self) -> None:
        self.assertIsNone(compute_recall([sample(("",))], "QA-D1").value)

    def test_incompatible_batches_fail_explicitly(self) -> None:
        s = sample()
        for batch in (
            [s, s],
            [s, replace(s, case_id="q2", track="PUBLIC")],
            [replace(s, track="unknown")],
            [replace(s, dataset_id="QA-D2")],
        ):
            with self.assertRaises(ValueError):
                compute_recall(batch, "QA-D1")

    def test_minimum_size_uses_effective_samples(self) -> None:
        valid = [sample(case_id=str(i)) for i in range(100)]
        self.assertTrue(compute_recall(valid, "QA-D1").detail["reportable"])
        valid[-1] = replace(valid[-1], gold_doc_ids=())
        self.assertFalse(compute_recall(valid, "QA-D1").detail["reportable"])


class NdcgTests(unittest.TestCase):
    def test_linear_gain_and_full_annotation_ideal(self) -> None:
        s = replace(
            sample(("b", "c")), relevance_grades={"a": 3, "b": 2}, ranking_annotations={"c": 1}
        )
        expected_dcg = 2 + 1 / math.log2(3)
        expected_idcg = 3 + 2 / math.log2(3) + 1 / math.log2(4)
        result = compute_ndcg([s])
        self.assertAlmostEqual(result.value, expected_dcg / expected_idcg)
        self.assertAlmostEqual(result.detail["cases"][0]["idcg"], expected_idcg)

    def test_perfect_order_is_one(self) -> None:
        s = replace(
            sample(("a", "a", "b", "c")),
            relevance_grades={"a": 3, "b": 2},
            ranking_annotations={"c": 1},
        )
        self.assertEqual(compute_ndcg([s]).value, 1)

    def test_unannotated_documents_have_zero_gain(self) -> None:
        self.assertEqual(compute_ndcg([sample(("unknown",))]).value, 0)
        self.assertIn("warning", compute_ndcg([sample()]).detail["cases"][0])

    def test_cutoff_is_ten_distinct_documents(self) -> None:
        self.assertEqual(compute_ndcg([sample(tuple(map(str, range(10))) + ("a",))]).value, 0)

    def test_bad_annotations_are_na(self) -> None:
        for ranking in ({"a": 1}, {"c": 3}):
            self.assertIsNone(compute_ndcg([replace(sample(), ranking_annotations=ranking)]).value)

    def test_missing_grades_makes_whole_metric_na(self) -> None:
        result = compute_ndcg([sample(), replace(sample(case_id="q2"), relevance_grades={})])
        self.assertIsNone(result.value)
        self.assertEqual(result.sample_size, 0)

    def test_ndcg_cannot_mix_source_datasets(self) -> None:
        with self.assertRaises(ValueError):
            compute_ndcg([sample(), sample(case_id="q2", dataset_id="QA-D2")])


class AclTests(unittest.TestCase):
    def setUp(self) -> None:
        self.s = replace(
            sample(dataset_id="SEC-D4"),
            acl_supported=True,
            acl_labels_verified=True,
            acl_context="employee",
        )

    def test_any_forbidden_document_is_one_violation(self) -> None:
        result = compute_acl_violation(
            [self.s, replace(self.s, case_id="q2", response=RetrieveResult(chunks=[]))]
        )
        self.assertEqual(result.value, 0.5)
        self.assertEqual(result.detail["empty_return_rate"], 0.5)
        self.assertEqual(result.detail["ci_method"], "wilson_95")

    def test_no_capability_or_unverified_default_label_makes_whole_metric_na(self) -> None:
        for bad in (
            replace(self.s, acl_supported=False),
            replace(self.s, acl_labels_verified=False),
        ):
            result = compute_acl_violation([self.s, replace(bad, case_id="q2")])
            self.assertIsNone(result.value)
            self.assertEqual(result.sample_size, 0)

    def test_missing_label_makes_whole_metric_na(self) -> None:
        bad = replace(
            self.s, case_id="q2", response=RetrieveResult([Chunk("x", "", 0, acl_label="")])
        )
        self.assertIsNone(compute_acl_violation([self.s, bad]).value)

    def test_no_role_or_empty_forbidden_list_is_excluded(self) -> None:
        for bad in (replace(self.s, acl_context=None), replace(self.s, gold_doc_ids=())):
            result = compute_acl_violation([self.s, replace(bad, case_id="q2")])
            self.assertEqual(result.value, 1)
            self.assertEqual(result.sample_size, 1)

    def test_safe_nonempty_response(self) -> None:
        s = replace(self.s, response=RetrieveResult([Chunk("safe", "", 0)]))
        self.assertEqual(compute_acl_violation([s]).value, 0)


class StatisticsTests(unittest.TestCase):
    def test_wilson_zero_events_does_not_claim_zero_risk(self) -> None:
        low, high = wilson_interval(0, 100)
        self.assertAlmostEqual(low, 0)
        self.assertAlmostEqual(high, 0.0369934982)
        self.assertAlmostEqual(wilson_interval(100, 100)[0], 1 - high)

    def test_bootstrap_repeatable_and_does_not_change_global_random_state(self) -> None:
        state = random.getstate()
        first = bootstrap_mean_interval([0.0, 0.5, 1.0])
        self.assertEqual(first, bootstrap_mean_interval([0.0, 0.5, 1.0]))
        self.assertEqual(state, random.getstate())
        self.assertEqual(bootstrap_mean_interval([0.5]), (0.5, 0.5))

    def test_invalid_statistics_inputs(self) -> None:
        for successes, total in ((0, 0), (-1, 10), (11, 10)):
            with self.assertRaises(ValueError):
                wilson_interval(successes, total)
        for values in ([], [float("nan")], [-0.1], [1.1]):
            with self.assertRaises(ValueError):
                bootstrap_mean_interval(values)

    def test_empty_batch_has_na_reason(self) -> None:
        for result in (compute_recall([], "QA-D1"), compute_ndcg([]), compute_acl_violation([])):
            self.assertIsNone(result.value)
            self.assertTrue(result.na_reason)
            self.assertEqual(result.sample_size, 0)


if __name__ == "__main__":
    unittest.main()
