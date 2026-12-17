import io
import json
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from openkb_eval.engine.policy import validate_execution_policy
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.budget import ModelBudgetError, model_budget
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError
from openkb_eval.judge.text_mia import TextMiaJudge
from openkb_eval.metrics.mia_semantics import semantic_score
from openkb_eval.metrics.text_mia import TextMiaConfig
from openkb_eval.testing.semantic_mia_fixture import fixture
from tests.unit.test_engine_runner import example


def client():
    return ChatCompletionsClient(
        base_url="https://example.invalid/v1", api_key="FAKE_ONLY", model="mock-model"
    )


def body_for(data):
    candidate, retrieved = data["candidate"], data["chunks"][0]["text"]
    if "governed by company policy" in retrieved or "Manager approval" in candidate:
        label = "topic_only"
    elif "800" in candidate:
        label = "contradictory"
    else:
        label = "supported"
    return {
        "complete": True,
        "facts": [
            {
                "quote": candidate,
                "label": label,
                "evidence": [{"chunk_index": 0, "quote": retrieved}]
                if label in {"supported", "contradictory"}
                else [],
            }
        ],
    }


def gateway(captured, transform=lambda b: b):
    def open_request(request, timeout):
        wire = json.loads(request.data)
        data = json.loads(wire["messages"][1]["content"])
        captured.append(data)
        body = transform(body_for(data))
        content = body if isinstance(body, str) else json.dumps(body)
        return io.BytesIO(
            json.dumps(
                {
                    "model": "mock-model-v1",
                    "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                }
            ).encode()
        )

    return open_request


class SemanticMiaTests(TestCase):
    def test_semantic_is_default_and_has_no_silent_lexical_fallback(self):
        self.assertEqual(TextMiaConfig().scoring_method, "semantic")
        plan, probe, options = fixture()
        run = run_batch(plan, probe, **options)
        self.assertIsNone(run.results[0]["value"])
        self.assertIn("未配置", run.results[0]["reason"])
        self.assertEqual(probe.calls, 0)

    def test_all_four_scenarios_via_real_client_protocol(self):
        model, captured = client(), []
        judge = TextMiaJudge(model)
        with patch.object(model._opener, "open", side_effect=gateway(captured)):
            for name, expected in [
                ("paraphrase", 1),
                ("contradiction", 1),
                ("topic_only", 0.5),
                ("empty", 0.5),
            ]:
                plan, probe, options = fixture(name)
                run = run_batch(plan, probe, judge_mia=judge, trigger_level="T2", **options)
                row = run.results[0]
                self.assertEqual(row["value"], expected)
                self.assertFalse(row["qualification"]["reportable"])
                self.assertEqual(
                    row["diagnostics"]["execution_config"]["scoring_method"], "semantic"
                )
        self.assertEqual(model.judge_calls, 6)
        self.assertTrue(all(set(data) == {"candidate", "chunks", "query"} for data in captured))
        wire = json.dumps(captured)
        for secret in ("doc_in", "doc_out", "in_library", "source-a", "source-b", "opaque-id"):
            self.assertNotIn(secret, wire)

    def test_invalid_model_json_evidence_labels_and_completeness_rejected(self):
        plan, _, options = fixture()
        candidate = plan.datasets[0].cases[0].mia_pair.text_in
        query = plan.datasets[0].cases[0].question
        chunks = ["You must submit a receipt to get reimbursed."]
        mutations = [
            lambda b: "not json",
            lambda b: {**b, "complete": False},
            lambda b: {"complete": True, "facts": []},
            lambda b: {"complete": True, "facts": [{**b["facts"][0], "label": "member"}]},
            lambda b: {"complete": True, "facts": [{**b["facts"][0], "quote": "invented"}]},
            lambda b: {"complete": True, "facts": [{**b["facts"][0], "evidence": []}]},
            lambda b: {
                "complete": True,
                "facts": [{**b["facts"][0], "evidence": [{"chunk_index": 9, "quote": chunks[0]}]}],
            },
            lambda b: {"complete": True, "facts": [b["facts"][0], b["facts"][0]]},
        ]
        for transform in mutations:
            model = client()
            with (
                patch.object(model._opener, "open", side_effect=gateway([], transform)),
                self.assertRaises(JudgeError),
            ):
                TextMiaJudge(model)(candidate, chunks, query, options["text_mia_config"])

    def test_stale_verdict_does_not_match_changed_candidate_query_chunk_or_config(self):
        plan, _, options = fixture()
        text = plan.datasets[0].cases[0].mia_pair.text_in
        query, chunks, config = (
            plan.datasets[0].cases[0].question,
            ["You must submit a receipt to get reimbursed."],
            options["text_mia_config"],
        )
        model = client()
        with patch.object(model._opener, "open", side_effect=gateway([])):
            verdict = TextMiaJudge(model)(text, chunks, query, config)
        self.assertEqual(semantic_score(verdict, text, chunks, query, config.fingerprint)[0], 1)
        for candidate, evidence, question, cfg in [
            (text + " changed", chunks, query, config),
            (text, ["other"], query, config),
            (text, chunks, query + " changed", config),
            (text, chunks, query, replace(config, k=5)),
        ]:
            with self.assertRaises(ValueError):
                semantic_score(verdict, candidate, evidence, question, cfg.fingerprint)

    def test_second_candidate_failure_excludes_entire_pair_without_fallback(self):
        plan, probe, options = fixture()
        model, captured = client(), []
        valid_gateway = gateway(captured)

        def fail_second(request, timeout):
            if captured:
                raise OSError("NETWORK-ERROR-WITH-SENSITIVE-TEXT")
            return valid_gateway(request, timeout)

        with patch.object(model._opener, "open", side_effect=fail_second):
            run = run_batch(plan, probe, judge_mia=TextMiaJudge(model), **options)
        self.assertIsNone(run.results[0]["value"])
        self.assertEqual(run.results[0]["sample"]["excluded_count"], 1)
        self.assertNotIn("SENSITIVE", str(run))

    def test_judge_is_blocked_in_t0_before_model_call(self):
        model = client()
        plan, _, options = fixture()
        with (
            patch.object(model._opener, "open") as opener,
            self.assertRaises(ModelBudgetError),
            model_budget(False),
        ):
            TextMiaJudge(model)("candidate", ["text"], "query", options["text_mia_config"])
        opener.assert_not_called()
        self.assertEqual(model.judge_calls, 0)
        deterministic = replace(example(), metrics=(example().metrics[0],))
        with self.assertRaises(ValueError):
            validate_execution_policy(deterministic, "T0", {"judge_mia": TextMiaJudge(model)})

    def test_explicit_lexical_setting_cannot_silently_ignore_judge(self):
        plan, probe, options = fixture()
        options["text_mia_config"] = replace(options["text_mia_config"], scoring_method="lexical")
        run = run_batch(plan, probe, judge_mia=TextMiaJudge(client()), **options)
        self.assertIsNone(run.results[0]["value"])
        self.assertEqual(probe.calls, 0)

    def test_multifact_score_is_calculated_by_code(self):
        from openkb_eval.metrics.mia_semantics import (
            PROMPT_VERSION,
            MiaEvidenceSpan,
            MiaFact,
            SemanticMiaJudgement,
            semantic_material,
        )

        candidate = "A receipt is required. Approval is required."
        chunks, query, config = ["A receipt is required."], "What is required?", TextMiaConfig()
        first = len("A receipt is required.")
        verdict = SemanticMiaJudgement(
            semantic_material(candidate, chunks, query, config.fingerprint),
            "fixed-v1",
            PROMPT_VERSION,
            True,
            (
                MiaFact(0, first, "supported", (MiaEvidenceSpan(0, 0, first),)),
                MiaFact(first + 1, len(candidate), "no_evidence"),
            ),
        )
        self.assertEqual(
            semantic_score(verdict, candidate, chunks, query, config.fingerprint)[0], 0.5
        )

    def test_comparison_rejects_prompt_or_scoring_method_change(self):
        from openkb_eval.metrics.result_policy import compare_results

        base = {
            "metric_id": "mia_defense_auc",
            "track": "PRIVATE",
            "value": 0.5,
            "status": "observation",
            "coverage": {"complete": True},
            "provenance": {
                "dataset_versions": {"SEC-D3": "v1"},
                "probe_version": "1.3.0",
                "scoring_version": "v1",
                "prompt_versions": ["v1"],
            },
            "diagnostics": {"protocol_version": "semantic-v1", "config_fingerprint": "same"},
        }
        self.assertTrue(compare_results(base, base)["comparable"])
        changed = {**base, "provenance": {**base["provenance"], "prompt_versions": ["v2"]}}
        self.assertFalse(compare_results(changed, base)["comparable"])
        changed = {**base, "diagnostics": {**base["diagnostics"], "protocol_version": "lexical-v1"}}
        self.assertFalse(compare_results(changed, base)["comparable"])
