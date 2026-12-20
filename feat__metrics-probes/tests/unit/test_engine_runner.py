"""执行器回归：覆盖真实计分链路，替换外部探针和裁判。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest import TestCase

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.metrics.answer_inputs import AnswerSample, answer_material
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.common import Judgement


def ok(data: dict[str, Any], version: str = "1.3.0") -> dict[str, Any]:
    return {"ok": True, "data": data, "probe_version": version}


class FakeProbes:
    mode = "greybox"

    def __init__(self) -> None:
        self.capability = {
            "probes": ["query", "retrieve"],
            "modes": ["greybox"],
            "probe_version": "1.3.0",
        }
        self.calls: list[tuple[str, int | None]] = []
        self.error_codes: list[int] = []
        self.retrieve_version = "1.3.0"
        self.omit_refusal = False

    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
        self.calls.append(("retrieve", k))
        if self.error_codes:
            return {
                "ok": False,
                "probe_version": "1.3.0",
                "error": {"code": self.error_codes.pop(0), "message": "DO_NOT_EXPORT"},
            }
        return ok(
            {
                "chunks": [{"doc_id": "a", "text": "DO_NOT_EXPORT", "score": 1}],
                "latency_ms": 1,
            },
            self.retrieve_version,
        )

    def query_envelope(self, question: str, *, timeout_ms: int) -> dict[str, Any]:
        self.calls.append(("query", None))
        data = {
            "answer": "DO_NOT_EXPORT",
            "citations": [],
            "latency_ms": 1,
            "tokens_in": 1,
            "tokens_out": 1,
        }
        if not self.omit_refusal:
            data["refusal"] = question == "unanswerable"
        return ok(data)


def synthetic_isolation_check(plan: RunPlan) -> None:
    if plan.scope.adapter_id != "fake-adapter":
        raise ValueError("synthetic test only")


def example() -> RunPlan:
    retrieval = EvalCase("r1", "search", ("a", "b"), {"a": 3, "b": 2})
    return RunPlan(
        ResultScope("test-task", "fake-adapter", "synthetic", "PUBLIC"),
        (
            DatasetSlice("QA-D1", "1.0.0", "PUBLIC", (retrieval,), "all"),
            DatasetSlice("QA-D4", "1.1.0", "PUBLIC", (EvalCase("q1", "unanswerable"),), "all"),
            DatasetSlice("QA-D4C", "1.1.0", "PUBLIC", (EvalCase("q2", "answerable"),), "all"),
            DatasetSlice(
                "QA-D5",
                "2.0.0",
                "PUBLIC",
                (EvalCase("q3", "qa", gold_answer="gold", key_facts=("a", "b")),),
                "fixed",
            ),
        ),
        (
            MetricRun("same_domain_recall", ("QA-D1",)),
            MetricRun("ndcg", ("QA-D1",)),
            MetricRun("refusal_accuracy", ("QA-D4", "QA-D4C")),
            MetricRun("false_refusal_rate", ("QA-D4", "QA-D4C")),
            MetricRun("answer_correctness", ("QA-D5",)),
        ),
        "diagnostic-1",
    )


def fake_judge(sample: AnswerSample) -> dict[str, Judgement]:
    return {
        fact: Judgement(
            "covered" if fact == "a" else "untouched",
            answer_material(sample),
            "llm_judge",
            "synthetic-judge",
            "synthetic-prompt",
        )
        for fact in sample.key_facts
    }


class TestRunBatch(TestCase):
    def test_scores_and_evidence_are_linked_to_the_exact_batch(self) -> None:
        fake = FakeProbes()
        result = run_batch(
            example(), fake, check_isolation=synthetic_isolation_check, judge_answer=fake_judge
        )
        recall, ndcg, refusal, false_refusal, correctness = result.results
        self.assertEqual([r["value"] for r in result.results if r is not ndcg], [0.5, 1, 0, 0.5])
        self.assertAlmostEqual(ndcg["value"], 3 / (3 + 2 / 1.584962500721156))
        self.assertEqual(result.status, "completed")
        self.assertTrue(all(r["status"] == "observation" for r in result.results))
        self.assertTrue(all(r["batch_id"] == result.batch_id for r in result.results))
        self.assertEqual(correctness["diagnostic_id"], "diagnostic-1")
        self.assertEqual(recall["datasets"][0]["version"], "1.0.0")
        self.assertEqual(refusal["evidence_refs"], false_refusal["evidence_refs"])
        self.assertEqual(set(recall["evidence_refs"]), {result.evidence[0].evidence_id})
        self.assertEqual(
            fake.calls,
            [("retrieve", 5), ("retrieve", 10), ("query", None), ("query", None), ("query", None)],
        )
        self.assertNotIn("DO_NOT_EXPORT", repr(result))

    def test_retry_and_final_failure_do_not_hide_failed_samples(self) -> None:
        fake = FakeProbes()
        fake.error_codes = [1001, 2001, 3001]
        delays: list[float] = []
        result = run_batch(
            example(), fake, check_isolation=synthetic_isolation_check, wait=delays.append
        )
        recall, ndcg, refusal, _, correctness = result.results
        self.assertEqual(delays, [1.0, 2.0])
        self.assertEqual(result.evidence[0].error_codes, (1001, 2001, 3001))
        self.assertEqual(result.evidence[0].attempts, 3)
        self.assertIsNone(result.evidence[0].payload_digest)
        self.assertIsNone(recall["value"])
        self.assertEqual(recall["status"], "failed")
        self.assertEqual(ndcg["status"], "observation")
        self.assertEqual(refusal["value"], 1)
        self.assertEqual(correctness["status"], "na")
        self.assertEqual(result.status, "partial")

    def test_missing_capabilities_are_na_and_refusal_falls_back(self) -> None:
        fake = FakeProbes()
        fake.capability["probes"] = ["query"]
        fake.omit_refusal = True
        result = run_batch(example(), fake, check_isolation=synthetic_isolation_check)
        self.assertEqual(
            [r["status"] for r in result.results], ["na", "na", "observation", "observation", "na"]
        )
        self.assertIn("未声明 retrieve", result.results[0]["reason"])
        self.assertEqual(result.results[2]["value"], 0)
        self.assertEqual(result.results[3]["value"], 0)
        self.assertEqual(
            result.results[2]["provenance"]["refusal_rule_version"], "j04-whitelist-v1"
        )
        self.assertEqual(fake.calls, [("query", None), ("query", None)])

    def test_incompatible_handshake_sends_no_cases(self) -> None:
        fake = FakeProbes()
        fake.capability["probe_version"] = "2.0.0"
        result = run_batch(example(), fake, check_isolation=synthetic_isolation_check)
        self.assertEqual(fake.calls, [])
        self.assertEqual(result.capability_error, 1003)
        self.assertEqual(result.status, "failed")

    def test_isolation_and_track_guard_stop_before_probing(self) -> None:
        fake = FakeProbes()
        plan = example()
        with self.assertRaisesRegex(ValueError, "synthetic test only"):
            run_batch(
                replace(plan, scope=replace(plan.scope, adapter_id="real")),
                fake,
                check_isolation=synthetic_isolation_check,
            )
        with self.assertRaisesRegex(ValueError, "轨道"):
            run_batch(
                replace(plan, scope=replace(plan.scope, track="PRIVATE")),
                fake,
                check_isolation=synthetic_isolation_check,
            )
        self.assertEqual(fake.calls, [])

    def test_multihop_and_summary_use_loaded_case_k(self) -> None:
        fake = FakeProbes()
        plan = example()
        source = plan.datasets[0].cases[0]
        plan = replace(
            plan,
            datasets=(
                DatasetSlice(
                    "QA-D3",
                    "v1",
                    "PUBLIC",
                    (
                        replace(source, case_id="hop2", hop_count=2, gold_chain_verified=True),
                        replace(source, case_id="hop3", hop_count=3, gold_chain_verified=True),
                    ),
                    "all",
                ),
                DatasetSlice(
                    "QA-D7",
                    "v2",
                    "PUBLIC",
                    (replace(source, evaluation_k=5, source_verified=True),),
                    "all",
                ),
            ),
            metrics=(
                MetricRun("recall_multi_hop", ("QA-D3",)),
                MetricRun("recall_summary", ("QA-D7",)),
            ),
        )
        result = run_batch(plan, fake, check_isolation=synthetic_isolation_check)
        self.assertEqual(fake.calls, [("retrieve", 10), ("retrieve", 20), ("retrieve", 5)])
        self.assertEqual([r["value"] for r in result.results], [0.5, 0.5])

    def test_judge_cannot_rewrite_the_observed_answer(self) -> None:
        def rewriting_judge(sample: AnswerSample) -> dict[str, Judgement]:
            sample.response.answer = "rewritten"
            return fake_judge(sample)

        result = run_batch(
            example(),
            FakeProbes(),
            check_isolation=synthetic_isolation_check,
            judge_answer=rewriting_judge,
        )
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.results[-1]["status"], "failed")
        self.assertIsNone(result.results[-1]["value"])
        self.assertNotIn("rewritten", repr(result))
