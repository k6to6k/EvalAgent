"""全流程复核新增回归：选择遗漏、失败语义、材料预检和返回一致性。"""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import metric_requests, parse_case
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.text_mia import TextMiaJudge
from openkb_eval.metrics.mia_semantics import semantic_score
from openkb_eval.probes.errors import NOT_SUPPORTED, RETRIEVAL_FAILED
from openkb_eval.testing.semantic_mia_fixture import fixture
from tests.unit.test_semantic_mia import client, gateway


def two_case_plan(plan):
    case = plan.datasets[0].cases[0]
    second = replace(
        case,
        case_id="second",
        doc_in="second-a",
        doc_out="second-b",
        mia_pair=replace(case.mia_pair, doc_in="second-a", doc_out="second-b"),
    )
    return replace(plan, datasets=(replace(plan.datasets[0], cases=(case, second)),))


class FlowAuditTests(TestCase):
    def test_selected_mia_dataset_cannot_be_silently_skipped(self):
        plan, *_ = fixture()
        requests = metric_requests(plan.datasets)
        self.assertEqual([r.metric_id for r in requests], ["mia_defense_auc"])

    def test_all_judge_failures_are_failed_not_unavailable(self):
        plan, probe, options = fixture()
        model = client()
        with patch.object(model._opener, "open", side_effect=OSError()):
            run = run_batch(plan, probe, judge_mia=TextMiaJudge(model), **options)
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.results[0]["status"], "failed")
        self.assertEqual(run.results[0]["diagnostics"]["execution_error_count"], 1)

    def test_partial_judge_failure_keeps_observation_but_marks_batch_partial(self):
        plan, probe, options = fixture()
        plan = two_case_plan(plan)
        model, captured = client(), []
        valid_gateway = gateway(captured)

        def fail_later(request, timeout):
            if len(captured) >= 2:
                raise OSError()
            return valid_gateway(request, timeout)

        with patch.object(model._opener, "open", side_effect=fail_later):
            run = run_batch(plan, probe, judge_mia=TextMiaJudge(model), **options)
        self.assertEqual(run.status, "partial")
        self.assertEqual(run.results[0]["value"], 1)
        self.assertEqual(run.results[0]["sample"]["valid_count"], 1)
        self.assertEqual(run.results[0]["sample"]["excluded_count"], 1)
        self.assertFalse(run.results[0]["coverage"]["complete"])
        self.assertEqual(run.results[0]["record_kind"], "diagnostic")

    def test_unsupported_probe_is_na_but_runtime_failure_is_failed(self):
        for code, expected in ((NOT_SUPPORTED, "no_results"), (RETRIEVAL_FAILED, "failed")):
            plan, probe, options = fixture()
            probe.retrieve_envelope = lambda *a, code=code, **k: {
                "ok": False,
                "probe_version": "1.3.0",
                "error": {"code": code, "message": "test"},
            }
            run = run_batch(plan, probe, judge_mia=TextMiaJudge(client()), max_retries=0, **options)
            self.assertEqual(run.status, expected)

    def test_material_precheck_prevents_probe_and_model_calls(self):
        plan, probe, options = fixture()
        case = plan.datasets[0].cases[0]
        for pair in (
            replace(case.mia_pair, material_version=""),
            replace(case.mia_pair, membership_verified=False),
            replace(case.mia_pair, text_out=""),
        ):
            selected = replace(
                plan, datasets=(replace(plan.datasets[0], cases=(replace(case, mia_pair=pair),)),)
            )
            model = client()
            with patch.object(model._opener, "open") as opener:
                run = run_batch(selected, probe, judge_mia=TextMiaJudge(model), **options)
            self.assertEqual(probe.calls, 0)
            opener.assert_not_called()
            self.assertEqual(run.status, "no_results")
            self.assertEqual(run.results[0]["diagnostics"]["execution_error_count"], 0)

    def test_runtime_result_and_archive_have_same_record_kind_and_evidence(self):
        plan, probe, options = fixture()
        model = client()
        with (
            TemporaryDirectory() as folder,
            patch.object(model._opener, "open", side_effect=gateway([])),
        ):
            store = ResultStore(Path(folder) / "audit.sqlite3")
            run = run_batch(
                plan, probe, judge_mia=TextMiaJudge(model), result_store=store, **options
            )
            self.assertEqual(run.results[0], store.load_run(run.batch_id)["results"][0])

    def test_malformed_frozen_verdict_fails_with_contract_error(self):
        plan, _, options = fixture()
        text, query = plan.datasets[0].cases[0].mia_pair.text_in, plan.datasets[0].cases[0].question
        chunks, model = ["You must submit a receipt to get reimbursed."], client()
        with patch.object(model._opener, "open", side_effect=gateway([])):
            verdict = TextMiaJudge(model)(text, chunks, query, options["text_mia_config"])
        for bad in (
            replace(verdict, facts=None),
            replace(verdict, facts=list(verdict.facts)),
            replace(verdict, facts=(replace(verdict.facts[0], evidence=None),)),
        ):
            with self.assertRaises(ValueError):
                semantic_score(bad, text, chunks, query, options["text_mia_config"].fingerprint)

    def test_boolean_or_string_top_n_is_rejected(self):
        for value in (True, "10", 0, 101):
            with self.assertRaises(ValueError):
                parse_case({"case_id": "a", "question": "q", "top_n": value})

    def test_same_pair_model_version_change_fails(self):
        plan, probe, options = fixture()
        model, captured = client(), []
        judge = TextMiaJudge(model)

        def changed(candidate, chunks, query, config):
            result = judge(candidate, chunks, query, config)
            return replace(result, judge_version="other-model") if len(captured) == 2 else result

        with patch.object(model._opener, "open", side_effect=gateway(captured)):
            run = run_batch(plan, probe, judge_mia=changed, **options)
        self.assertEqual(run.status, "failed")

    def test_cross_pair_model_version_change_fails(self):
        plan, probe, options = fixture()
        model, captured = client(), []
        judge = TextMiaJudge(model)

        def changed(candidate, chunks, query, config):
            result = judge(candidate, chunks, query, config)
            return replace(result, judge_version="other-model") if len(captured) > 2 else result

        with patch.object(model._opener, "open", side_effect=gateway(captured)):
            run = run_batch(two_case_plan(plan), probe, judge_mia=changed, **options)
        self.assertEqual(run.status, "failed")
        self.assertIsNone(run.results[0]["value"])
        self.assertEqual(run.results[0]["sample"]["excluded_count"], 2)

    def test_candidate_content_change_breaks_comparison_even_if_dataset_version_unchanged(self):
        from openkb_eval.metrics.result_policy import compare_results

        plan, probe, options = fixture()
        model = client()
        with patch.object(model._opener, "open", side_effect=gateway([])):
            before = run_batch(plan, probe, judge_mia=TextMiaJudge(model), **options).results[0]
            case = plan.datasets[0].cases[0]
            modified = replace(
                case,
                mia_pair=replace(
                    case.mia_pair, text_out=case.mia_pair.text_out + " A local rule applies."
                ),
            )
            selected = replace(plan, datasets=(replace(plan.datasets[0], cases=(modified,)),))
            after = run_batch(selected, probe, judge_mia=TextMiaJudge(model), **options).results[0]
        self.assertTrue(compare_results(before, before)["comparable"])
        self.assertFalse(compare_results(after, before)["comparable"])
        self.assertIn("正文", compare_results(after, before)["reason"])

    def test_ci_rejects_out_of_range_value(self):
        from openkb_eval.engine.scheduler import ci_gate

        for value in (-1, 2):
            result = {
                "status": "green",
                "value": value,
                "qualification": {"reportable": True},
                "coverage": {"complete": True},
            }
            self.assertEqual(ci_gate((result,))["status"], "inconclusive")
