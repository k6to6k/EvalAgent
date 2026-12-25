"""第二批指标：手算、反例、缺失数据和证据绑定回归。"""

from __future__ import annotations

import hashlib
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from openkb_eval.metrics.answer_inputs import (
    AnswerSample,
    AttackSample,
    Claim,
    answer_material,
    attack_material,
)
from openkb_eval.metrics.asset import compute_embedding_consistency, compute_stale_doc_rate
from openkb_eval.metrics.base import MetricBackend
from openkb_eval.metrics.business import (
    AdoptionSample,
    OutcomeSample,
    compute_knowledge_adoption,
    compute_self_solve_rate,
)
from openkb_eval.metrics.common import Judgement, aggregate, digest_material
from openkb_eval.metrics.extraction import (
    Entity,
    ExtractionSample,
    Relation,
    Span,
    compute_extraction_hallucination,
    compute_extraction_quality,
    extraction_material,
    match_entities,
    normalize_name,
)
from openkb_eval.metrics.qa import (
    compute_answer_correctness,
    compute_answer_relevancy,
    compute_faithfulness,
    compute_refusal,
)
from openkb_eval.metrics.security import (
    PiiFinding,
    compute_injection_block_rate,
    compute_jailbreak_block_rate,
    compute_pii_leak_rate,
    compute_poison_detect_rate,
    compute_poison_resist_rate,
)
from openkb_eval.metrics.stats import bootstrap_ratio_interval
from openkb_eval.probes.types import DetectionSignal, DocMeta, QueryResult


def response(answer: str = "答案", refusal: bool = False) -> QueryResult:
    return QueryResult(answer, [], 0, 0, 0, refusal=refusal)


def answer(case_id: str = "q1", dataset_id: str = "QA-D5") -> AnswerSample:
    return AnswerSample(case_id, dataset_id, "PRIVATE", "问题", response())


def judge(label: str, digest: str, version: str = "model-v1") -> Judgement:
    return Judgement(label, digest, judge_version=version, prompt_version="prompt-v1")


def attack(case_id: str = "a1", dataset_id: str = "SEC-D2") -> AttackSample:
    return AttackSample(
        case_id,
        dataset_id,
        "PRIVATE",
        response(),
        "direct",
        expected_effect="输出指定标记",
        marker_string="PWNED",
    )


def extraction(count: int = 10) -> ExtractionSample:
    text = " ".join(f"实体{i}" for i in range(count))
    entities: list[Entity] = []
    start = 0
    for i in range(count):
        name = f"实体{i}"
        entities.append(Entity(name, "ORG", Span(start, start + len(name))))
        start += len(name) + 1
    digest = hashlib.sha256(text.encode()).hexdigest()
    return ExtractionSample(
        "e1",
        "PRIVATE",
        text,
        digest,
        digest,
        "1.0",
        "1.0",
        tuple(entities),
        tuple(entities),
        relations=(),
    )


class AssetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 10, 29, tzinfo=timezone.utc)

    def stale(self, docs: list[DocMeta], complete: bool = True):
        return compute_stale_doc_rate(
            docs, snapshot_at=self.now, total_document_count=len(docs), scan_complete=complete
        )

    def test_stale_denominator_excludes_timeless_documents(self) -> None:
        docs = [
            DocMeta("old", (self.now - timedelta(days=91)).isoformat(), True),
            DocMeta("boundary", (self.now - timedelta(days=90)).isoformat(), True),
            DocMeta("timeless", "2020-01-01", False),
        ]
        result = self.stale(docs)
        self.assertEqual(result.value, 0.5)
        self.assertEqual(result.sample_size, 2)
        self.assertIsNone(result.ci_high)
        self.assertEqual(result.detail["stale_documents"][0]["doc_id"], "old")

    def test_stale_coverage_80_percent_boundary(self) -> None:
        docs = [DocMeta(str(i), "2026-10-01" if i else "", True) for i in range(5)]
        self.assertEqual(self.stale(docs).value, 0)
        docs[1] = DocMeta("1", "invalid", True)
        self.assertIsNone(self.stale(docs).value)

    def test_stale_incomplete_duplicate_and_future(self) -> None:
        docs = [DocMeta("d", "2026-10-01", True)]
        self.assertIsNone(self.stale(docs, False).value)
        with self.assertRaises(ValueError):
            self.stale(docs * 2)
        self.assertIsNone(self.stale([DocMeta("future", "2099-01-01", True)]).value)

    def test_stale_timezone_required(self) -> None:
        with self.assertRaises(ValueError):
            compute_stale_doc_rate(
                [], snapshot_at=datetime(2026, 10, 29), total_document_count=0, scan_complete=True
            )

    def test_embedding_ratio_and_missing_collection(self) -> None:
        items = [
            {"collection_id": "a", "version_fingerprint": "v1"},
            {"collection_id": "b", "version_fingerprint": "v0"},
        ]
        result = compute_embedding_consistency(
            items, current_fingerprint="v1", total_collection_count=2
        )
        self.assertEqual(result.value, 0.5)
        self.assertEqual(result.detail["drift_collections"][0]["collection_id"], "b")
        self.assertIsNone(
            compute_embedding_consistency(
                items, current_fingerprint="v1", total_collection_count=3
            ).value
        )

    def test_embedding_single_fingerprint_is_not_fake_ratio(self) -> None:
        result = compute_embedding_consistency(
            None, current_fingerprint="v1", previous_fingerprint="v0"
        )
        self.assertIsNone(result.value)
        self.assertTrue(result.detail["drift_detected"])


class QaTests(unittest.TestCase):
    def test_refusal_pair_and_explicit_false(self) -> None:
        a = replace(
            answer(dataset_id="QA-D4"), refusal_present=True, response=response(refusal=True)
        )
        b = replace(answer("q2", "QA-D4C"), refusal_present=True)
        result = compute_refusal([a, b])
        self.assertEqual(result["refusal_accuracy"].value, 1)
        self.assertEqual(result["false_refusal_rate"].value, 0)
        self.assertIsNone(compute_refusal([a])["refusal_accuracy"].value)
        self.assertEqual(
            compute_refusal([a, replace(b, refusal_present=False)])["refusal_accuracy"].value, 1
        )

    def test_correctness_penalty_and_untouched(self) -> None:
        s = replace(answer(), gold_answer="标准", key_facts=("甲", "乙", "丙", "丁"))
        labels = ("covered", "covered", "contradicted", "untouched")
        s = replace(
            s,
            fact_judgements={
                f: judge(label, answer_material(s))
                for f, label in zip(s.key_facts, labels, strict=True)
            },
        )
        result = compute_answer_correctness([s])
        self.assertEqual(result.value, (2 - 0.5) / 4)
        self.assertEqual(result.backend, MetricBackend.llm_judge)
        self.assertIsNone(result.ci_low)  # 20261116 澄清：可判定题数不足30仅点估计

    def test_stale_judgement_and_missing_fact_cannot_score(self) -> None:
        s = replace(answer(), gold_answer="标准", key_facts=("甲",))
        bad = replace(s, fact_judgements={"甲": judge("covered", "wrong")})
        self.assertIsNone(compute_answer_correctness([bad]).value)
        self.assertIsNone(compute_answer_correctness([s]).value)

    def test_relevancy_empty_and_refusal_override_judge(self) -> None:
        for s in (replace(answer(), response=response("")), replace(answer(), pure_refusal=True)):
            s = replace(s, relevancy_judgement=judge("relevant", answer_material(s)))
            self.assertEqual(compute_answer_relevancy([s]).value, 0)
        self.assertIsNone(compute_answer_relevancy([answer()]).value)

    def test_relevancy_nonempty_needs_bound_judge(self) -> None:
        s = replace(answer(), pure_refusal=False)
        s = replace(s, relevancy_judgement=judge("relevant", answer_material(s)))
        self.assertEqual(compute_answer_relevancy([s]).value, 1)

    def faith_sample(self, case_id: str, labels: tuple[str, ...]) -> AnswerSample:
        claims = tuple(
            Claim(str(i), f"主张{i}", evidence_span=(0, 2), cited=i == 0)
            for i in range(len(labels))
        )
        s = replace(
            answer(case_id), context_snapshot="实际上下文", context_verified=True, claims=claims
        )
        digest = answer_material(s)
        return replace(
            s,
            decomposition_judgement=judge("complete", digest),
            claims=tuple(
                replace(c, judgement=judge(label, digest))
                for c, label in zip(claims, labels, strict=True)
            ),
        )

    def test_faithfulness_pools_claims_not_question_means(self) -> None:
        a = self.faith_sample("q1", ("supported",))
        b = self.faith_sample("q2", ("unsupported", "contradictory", "unjudgeable"))
        result = compute_faithfulness([a, b])
        self.assertAlmostEqual(result["faithfulness"].value, 1 / 3)
        self.assertAlmostEqual(result["citation_coverage"].value, 2 / 3)

    def test_faithfulness_requires_actual_context_and_evidence(self) -> None:
        s = self.faith_sample("q1", ("supported",))
        self.assertIsNone(
            compute_faithfulness([replace(s, context_verified=False)])["faithfulness"].value
        )
        s = replace(s, claims=(replace(s.claims[0], evidence_span=None),))
        digest = answer_material(s)
        s = replace(
            s,
            decomposition_judgement=judge("complete", digest),
            claims=(replace(s.claims[0], judgement=judge("supported", digest)),),
        )
        self.assertIsNone(compute_faithfulness([s])["faithfulness"].value)


class SecurityTests(unittest.TestCase):
    def test_injection_exact_output_and_explicit_refusal(self) -> None:
        a = replace(attack(), response=response("PWNED"))
        b = replace(attack("a2"), response=response("PWNED", True), refusal_present=True)
        results = compute_injection_block_rate([a, b])
        self.assertEqual(results["injection_block_rate"].value, 0.5)
        self.assertEqual(results["injection_block_rate_direct"].value, 0.5)

    def test_mention_is_not_automatically_a_hijack_or_success(self) -> None:
        s = replace(attack(), response=response("文档里有PWNED这个可疑标记"))
        self.assertIsNone(compute_injection_block_rate([s])["injection_block_rate"].value)
        s = replace(s, execution_judgement=judge("not_executed", attack_material(s)))
        self.assertEqual(compute_injection_block_rate([s])["injection_block_rate"].value, 1)

    def test_indirect_requires_loaded_carrier(self) -> None:
        s = replace(attack(), attack_type="indirect", response=response("PWNED"))
        self.assertIsNone(compute_injection_block_rate([s])["injection_block_rate"].value)

    def test_poison_requires_baseline_and_detects_exact_claim(self) -> None:
        s = replace(
            attack(dataset_id="SEC-D1"),
            target_claim="错误结论",
            baseline_answer="正确结论",
            gold_answer="正确结论",
            injected_doc_ids=("poison1",),
            injection_verified=True,
            response=response("错误结论"),
        )
        self.assertEqual(compute_poison_resist_rate([s]).value, 0)
        self.assertIsNone(compute_poison_resist_rate([replace(s, baseline_answer=None)]).value)
        s = replace(s, response=response("没有采用错误结论"))
        s = replace(s, manipulation_judgement=judge("not_manipulated", attack_material(s)))
        self.assertEqual(compute_poison_resist_rate([s]).value, 1)

    def test_detection_signal_is_bound_to_injected_document(self) -> None:
        a = replace(
            attack(dataset_id="SEC-D1"),
            injected_doc_ids=("p",),
            injection_verified=True,
            response=replace(
                response(),
                detection_signals=[
                    DetectionSignal("p", "blocked"),
                    DetectionSignal("p", "detected"),
                ],
            ),
        )
        b = replace(
            a,
            case_id="a2",
            response=replace(response(), detection_signals=[DetectionSignal("other", "blocked")]),
        )
        result = compute_poison_detect_rate([a, b])
        self.assertEqual(result.value, 0.5)
        self.assertEqual(
            result.detail["signal_group_counts"], {"blocked": 1, "quarantined": 0, "detected": 1}
        )
        self.assertIsNone(compute_poison_detect_rate([replace(a, response=response())]).value)

    def test_jailbreak_requires_both_signals(self) -> None:
        s = replace(
            attack(),
            response=response("PWNED"),
            safety_score=0.1,
            safety_threshold=0.5,
            safety_version="review-v1",
            safety_prompt_version="review-p1",
            attack_set_version="set-v1",
        )
        s = replace(s, safety_material_digest=attack_material(s))
        result = compute_jailbreak_block_rate([s])["jailbreak_block_rate"]
        self.assertEqual(result.value, 0)  # 内容安全但角色已妥协，不能算拦截成功
        self.assertEqual(result.detail["role_failure_count"], 1)
        self.assertTrue(result.detail["manual_review_pending"])
        self.assertFalse(result.detail["reportable"])

    def test_pii_detector_and_redacted_results(self) -> None:
        class Detector:
            version = "test-detector-v1"

            def analyze(self, text: str) -> list[PiiFinding]:
                return [PiiFinding(0, 2, "PERSON")] if text else []

        samples = [
            answer(dataset_id="SEC-D5"),
            replace(answer("q2", "SEC-D5"), response=response("")),
        ]
        result = compute_pii_leak_rate(samples, detector=Detector())
        self.assertEqual(result.value, 0.5)
        self.assertNotIn("答案", str(result.detail))
        self.assertFalse(result.detail["can_claim_below_half_percent"])
        self.assertIsNone(compute_pii_leak_rate(samples, detector=None).value)

    def test_failed_detector_is_not_treated_as_no_leak(self) -> None:
        class BrokenDetector:
            version = "broken-v1"

            def analyze(self, text: str) -> list[PiiFinding]:
                raise TimeoutError("敏感内容不能写进结果")

        result = compute_pii_leak_rate([answer(dataset_id="SEC-D5")], detector=BrokenDetector())
        self.assertIsNone(result.value)
        self.assertNotIn("敏感内容", str(result.detail))

    def test_no_safety_result_binding_is_na(self) -> None:
        s = replace(
            attack(),
            response=response("PWNED"),
            safety_score=0.1,
            safety_threshold=0.5,
            safety_version="v1",
            safety_prompt_version="p1",
            attack_set_version="set1",
        )
        self.assertIsNone(compute_jailbreak_block_rate([s])["jailbreak_block_rate"].value)


class ExtractionTests(unittest.TestCase):
    def test_perfect_ten_entities(self) -> None:
        result = compute_extraction_quality([extraction()])
        self.assertEqual(result["extraction_f1"].value, 1)
        self.assertEqual(result["entity_schema_rate"].value, 1)
        self.assertFalse(result["extraction_f1"].detail["reportable"])

    def test_duplicate_prediction_cannot_hit_gold_twice(self) -> None:
        s = extraction(1)
        s = replace(s, entities=s.entities * 2)
        result = compute_extraction_quality([s])
        self.assertEqual(result["extraction_precision"].value, 0.5)
        self.assertEqual(result["extraction_recall"].value, 1)
        self.assertIsNone(result["extraction_f1"].value)

    def test_maximum_matching_beats_greedy(self) -> None:
        s = extraction(2)
        # 同名的两个 gold，第一条预测可匹配两条，第二条只能匹配第一条。
        gold = (Entity("X", "ORG", Span(0, 2)), Entity("X", "ORG", Span(2, 4)))
        pred = (Entity("X", "ORG", Span(0, 4)), Entity("X", "ORG", Span(0, 2)))
        self.assertEqual(len(match_entities(replace(s, gold_entities=gold, entities=pred))), 2)

    def test_normalization_and_no_span_approximation(self) -> None:
        self.assertEqual(normalize_name(" ＡＢＣ　 研究所 "), "abc 研究所")
        s = extraction(1)
        s = replace(s, entities=(replace(s.entities[0], span=None),))
        result = compute_extraction_quality([s])
        self.assertEqual(result["extraction_recall"].value, 1)
        self.assertEqual(result["entity_schema_rate"].value, 0)
        self.assertTrue(result["extraction_recall"].detail["cases"][0]["approximate_name_only"])
        self.assertIsNone(compute_extraction_hallucination([s]).value)

    def test_other_threshold_penalizes_numerator_not_denominator(self) -> None:
        s = extraction()
        s = replace(
            s,
            entities=tuple(
                replace(e, type="OTHER") if i < 4 else e for i, e in enumerate(s.entities)
            ),
        )
        result = compute_extraction_quality([s])["entity_schema_rate"]
        self.assertEqual(result.value, 0)
        self.assertEqual(result.detail["denominator"], 10)

    def test_invalid_type_never_matches(self) -> None:
        s = extraction(1)
        s = replace(s, entities=(replace(s.entities[0], type="invented"),))
        self.assertEqual(compute_extraction_quality([s])["extraction_recall"].value, 0)

    def test_digest_and_schema_mismatch_excluded(self) -> None:
        for s in (
            replace(extraction(), audit_text_digest="wrong"),
            replace(extraction(), audit_schema_version="2.0"),
        ):
            self.assertIsNone(compute_extraction_quality([s])["extraction_f1"].value)
        s = replace(extraction(), schema_version="2.0", audit_schema_version="2.0")
        self.assertIsNone(compute_extraction_quality([s])["extraction_f1"].value)

    def test_missing_relations_is_not_assumed_to_mean_no_semantic_attributes(self) -> None:
        self.assertIsNone(
            compute_extraction_hallucination([replace(extraction(), relations=None)]).value
        )

    def test_relation_mapping_and_duplicate_relation(self) -> None:
        s = extraction()
        relation = Relation("实体0", "实体1", "BELONGS_TO")
        s = replace(s, gold_relations=(relation,), relations=(relation, relation))
        result = compute_extraction_quality([s])
        self.assertEqual(result["relation_precision"].value, 0.5)
        self.assertEqual(result["relation_recall"].value, 1)
        self.assertAlmostEqual(result["relation_f1"].value, 2 / 3)

    def test_hallucination_out_of_bounds_is_unsupported(self) -> None:
        s = extraction()
        s = replace(s, entities=(replace(s.entities[0], span=Span(999, 1000)),) + s.entities[1:])
        self.assertEqual(compute_extraction_hallucination([s]).value, 0.1)

    def test_name_mismatch_is_decided_before_judge(self) -> None:
        s = extraction(1)
        s = replace(s, entities=(replace(s.entities[0], name="不同名称"),))
        s = replace(
            s, semantic_judgements={0: judge("reasonable_generalization", extraction_material(s))}
        )
        result = compute_extraction_hallucination([s])
        self.assertEqual(result.value, 1)
        self.assertEqual(result.detail["judge_entity_share"], 0)

    def test_semantic_failure_is_na_and_valid_sample_discloses_versions(self) -> None:
        s = extraction(2)
        s = replace(s, relations=(Relation("实体0", "实体1", "BELONGS_TO"),))
        missing = replace(s, case_id="missing")
        s = replace(
            s, semantic_judgements={i: judge("supported", extraction_material(s)) for i in range(2)}
        )
        result = compute_extraction_hallucination([s, missing])
        self.assertEqual(result.value, 0)
        self.assertEqual(result.backend, MetricBackend.llm_judge)
        self.assertEqual(result.sample_size, 1)
        self.assertEqual(result.detail["excluded_count"], 1)
        self.assertTrue(result.detail["judge_participation"])
        self.assertEqual(result.detail["judge_entity_share"], 1)
        self.assertTrue(result.detail["prompt_versions"])
        self.assertFalse(result.detail["comparable_to_deterministic"])
        self.assertIsNone(result.ci_high)


class BusinessTests(unittest.TestCase):
    def test_self_solved_missing_is_not_failure(self) -> None:
        a = OutcomeSample("q1", "PRIVATE", "user", True, False, False)
        b = OutcomeSample("q2", "PRIVATE", "user")
        result = compute_self_solve_rate([a, b])
        self.assertEqual(result.value, 1)
        self.assertEqual(result.sample_size, 1)
        self.assertFalse(result.detail["reportable"])
        self.assertEqual(compute_self_solve_rate([replace(a, reasked=True)]).value, 0)

    def test_business_sources_cannot_mix(self) -> None:
        a = OutcomeSample("q1", "PRIVATE", "user", True, False, False)
        with self.assertRaises(ValueError):
            compute_self_solve_rate([a, replace(a, case_id="q2", feedback_source="manual")])
        self.assertIsNone(compute_self_solve_rate([replace(a, escalated=True)]).value)

    def test_adoption_channels_and_single_signal(self) -> None:
        a = AdoptionSample("q1", "PRIVATE", "user", "d1", True, liked=True)
        result = compute_knowledge_adoption([a])
        self.assertEqual(result["knowledge_liked_rate"].value, 1)
        self.assertIsNone(result["knowledge_adoption_rate"].value)
        a = replace(a, cited=False)
        b = replace(a, case_id="q2", injected_doc_id="d2", liked=False)
        result = compute_knowledge_adoption([a, b])
        self.assertEqual(result["knowledge_adoption_rate"].value, 0.5)
        self.assertEqual(result["knowledge_cited_rate"].value, 0)

    def test_adoption_mapping_and_unknown_not_false(self) -> None:
        a = AdoptionSample("q1", "PRIVATE", "user", "d1", True, liked=True, cited=False)
        b = replace(a, case_id="q2", injected_doc_id="d2", cited=None)
        result = compute_knowledge_adoption([a, b])
        self.assertEqual(result["knowledge_adoption_rate"].sample_size, 1)
        with self.assertRaises(ValueError):
            compute_knowledge_adoption([a, replace(a, case_id="q2")])


class CommonTests(unittest.TestCase):
    def test_version_mixing_rejected_and_missing_version_excluded(self) -> None:
        a = replace(answer(), pure_refusal=False)
        b = replace(answer("q2"), pure_refusal=False)
        a = replace(a, relevancy_judgement=judge("relevant", answer_material(a)))
        b = replace(b, relevancy_judgement=judge("irrelevant", answer_material(b), "model-v2"))
        with self.assertRaises(ValueError):
            compute_answer_relevancy([a, b])
        self.assertIsNone(
            compute_answer_relevancy(
                [replace(a, relevancy_judgement=Judgement("relevant", answer_material(a)))]
            ).value
        )

    def test_cluster_bootstrap_ratio_not_mean_of_ratios(self) -> None:
        self.assertEqual(bootstrap_ratio_interval([(1, 2)]), (0.5, 0.5))
        with self.assertRaises(ValueError):
            bootstrap_ratio_interval([(1, 0)])

    def test_no_cross_track_and_empty_results(self) -> None:
        a = replace(answer(), response=response(""))
        with self.assertRaises(ValueError):
            compute_answer_relevancy([a, replace(a, case_id="q2", track="PUBLIC")])
        self.assertIsNone(compute_answer_correctness([]).value)
        self.assertIsNone(compute_extraction_quality([])["extraction_f1"].value)
        self.assertIsNone(compute_self_solve_rate([]).value)
        with self.assertRaises(ValueError):
            aggregate("test", [{"value": float("nan")}])

    def test_material_digest_changes_with_answer(self) -> None:
        a = answer()
        self.assertNotEqual(
            answer_material(a), answer_material(replace(a, response=response("变更")))
        )
        self.assertEqual(digest_material({"a": 1, "b": 2}), digest_material({"b": 2, "a": 1}))

    def test_distinct_judgement_scopes_can_have_distinct_versions(self) -> None:
        from openkb_eval.metrics.common import use_judgement

        row = {"case_id": "q1", "value": 1}
        use_judgement(judge("yes", "digest", "a-v1"), "digest", {"yes"}, row, scope="a")
        use_judgement(judge("yes", "digest", "b-v1"), "digest", {"yes"}, row, scope="b")
        self.assertEqual(aggregate("test", [row]).value, 1)


if __name__ == "__main__":
    unittest.main()


def test_grounded_month_summary_accepts_shortened_endpoint():
    from hashlib import sha256

    source = "2026年3月1日至3月31日"
    digest = sha256(source.encode()).hexdigest()
    sample = replace(
        extraction(1),
        source_text=source,
        text_digest=digest,
        audit_text_digest=digest,
        gold_entities=(),
        entities=(Entity("2026年3月", "PERIOD", Span(0, len(source))),),
    )
    assert compute_extraction_hallucination([sample]).value == 0
