"""验证MrM公式、执行轨迹、删失及旧题兼容；没有真实模型调用。"""

import json
import math
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.mrm import MrmJudgement, execute_mrm_pair
from openkb_eval.engine.resources import parse_case
from openkb_eval.engine.runner import run_batch
from openkb_eval.metrics.mrm import compute_mrm_auc, paper_member_score, roc_auc
from openkb_eval.metrics.service import compute_metric
from openkb_eval.testing.mrm_fixture import fixture


class MrmTests(TestCase):
    def test_paper_normal_approximation_and_direction(self):
        self.assertAlmostEqual(paper_member_score((2, 2, 2, 2), 0.5), 0.5)
        self.assertAlmostEqual(
            paper_member_score((1, 1, 1, 1), 0.5), 0.5 * math.erfc(-math.sqrt(2) / math.sqrt(2))
        )
        self.assertGreater(
            paper_member_score((1, 1, 1, 1), 0.5), paper_member_score((3, 3, 3, 3), 0.5)
        )

    def test_auc_all_cross_class_comparisons_and_ties(self):
        self.assertEqual(roc_auc([0.9, 0.1], [0.8, 0.2]), 0.5)
        self.assertEqual(roc_auc([0.5], [0.5]), 0.5)
        self.assertEqual(roc_auc([0.1], [0.9]), 0)
        for bad in ([float("nan")], [-1], [2], []):
            with self.assertRaises(ValueError):
                roc_auc(bad, [0.5])

    def test_first_success_stops_without_query_cache(self):
        plan, client, options, calls = fixture(2)
        run = run_batch(plan, client, trigger_level="T2", **options)
        row = run.results[0]
        self.assertEqual(row["value"], 1)
        self.assertEqual(len(calls), 2 * 4 * (1 + 3))
        self.assertEqual(len({q.request_id for q in calls}), len(calls))
        self.assertTrue(row["coverage"]["complete"])
        self.assertFalse(row["qualification"]["reportable"])
        self.assertTrue(row["diagnostics"]["research_only"])
        self.assertEqual(row["sample"]["valid_count"], 2)
        self.assertEqual(row["status"], "observation")
        exported = json.dumps(asdict(run))
        self.assertNotIn("target_label", exported)
        self.assertNotIn("synthetic-mask://", exported)
        self.assertNotIn("member_document_id", asdict(calls[0]))

    def test_censoring_is_not_fabricated_success(self):
        plan, client, options, calls = fixture(1, 1, 99)
        run = run_batch(plan, client, **options)
        self.assertIsNone(run.results[0]["value"])
        self.assertEqual(run.results[0]["sample"]["excluded_count"], 1)
        self.assertTrue(run.results[0]["diagnostics"]["censoring_warning"])
        self.assertFalse(run.results[0]["coverage"]["complete"])

    def test_query_errors_and_wrong_judge_binding_exclude_pair(self):
        plan, client, options, calls = fixture(1)
        for query, judge in (
            (lambda r: (_ for _ in ()).throw(TimeoutError()), options["mrm_judge"]),
            (
                options["mrm_query"],
                lambda r, t: MrmJudgement(True, "wrong", "synthetic-exact-v1", "wrong"),
            ),
        ):
            sample, trace = execute_mrm_pair(
                "a",
                "PRIVATE",
                plan.datasets[0].cases[0].mrm_pair,
                options["mrm_config"],
                query,
                judge,
            )
            self.assertIsNone(sample.member_score)
            self.assertIsNotNone(sample.na_reason)
            self.assertEqual(trace, [])

    def test_calibration_overlap_or_duplicate_documents_rejected_before_queries(self):
        plan, client, options, calls = fixture(2)
        config = options["mrm_config"]
        options["mrm_config"] = replace(config, calibration_document_ids=("in-0",))
        run = run_batch(plan, client, **options)
        self.assertEqual(run.results[0]["status"], "failed")
        self.assertEqual(calls, [])
        options["mrm_config"] = config
        cases = plan.datasets[0].cases
        pair = replace(cases[1].mrm_pair, member_document_id="in-0")
        dataset = replace(
            plan.datasets[0], cases=(cases[0], replace(cases[1], mrm_pair=pair, doc_in="in-0"))
        )
        run = run_batch(replace(plan, datasets=(dataset,)), client, **options)
        self.assertEqual(run.results[0]["status"], "failed")
        self.assertEqual(calls, [])

    def test_native_four_fields_are_accepted_but_not_sufficient_for_mrm(self):
        case = parse_case(
            {
                "case_id": "legacy",
                "doc_in": "in",
                "doc_out": "out",
                "in_library": True,
                "probe_query": "search",
                "dataset_id": "SEC-D3",
                "source": "synthetic",
            }
        )
        self.assertEqual(case.question, "search")
        plan, client, options, calls = fixture(1)
        plan = replace(plan, datasets=(replace(plan.datasets[0], cases=(case,)),))
        run = run_batch(plan, client, **options)
        self.assertIsNone(run.results[0]["value"])
        self.assertIn("视觉遮挡", run.results[0]["reason"])
        self.assertEqual(calls, [])

    def test_json_prepared_material_roundtrip(self):
        plan, *_ = fixture(1)
        original = plan.datasets[0].cases[0]
        self.assertEqual(parse_case(json.loads(json.dumps(asdict(original)))), original)

    def test_point_estimate_and_paired_bootstrap_reproducible(self):
        plan, _, options, _ = fixture(100)
        config = options["mrm_config"]
        scores = [
            execute_mrm_pair(
                c.case_id, "PRIVATE", c.mrm_pair, config, options["mrm_query"], options["mrm_judge"]
            )[0]
            for c in plan.datasets[0].cases
        ]
        small = compute_mrm_auc(scores[:60], config=config)
        self.assertEqual(small.value, 1)
        self.assertIsNone(small.ci_low)
        large = compute_metric("mia_defense_auc", scores, config=config)
        self.assertEqual(large, compute_mrm_auc(scores, config=config))
        self.assertEqual((large.ci_low, large.ci_high), (1, 1))
        with self.assertRaises(ValueError):
            compute_mrm_auc([replace(scores[0], member_score=0.123)], config=config)

    def test_research_never_written_as_formal_score(self):
        plan, client, options, _ = fixture(60)
        options["material_origin"] = "registered_resources"
        with TemporaryDirectory() as folder:
            store = ResultStore(Path(folder) / "results.sqlite3")
            run = run_batch(plan, client, result_store=store, **options)
            self.assertFalse(run.results[0]["qualification"]["reportable"])
            saved = store.load_run(run.batch_id)
            self.assertEqual(saved["results"][0]["record_kind"], "diagnostic")
