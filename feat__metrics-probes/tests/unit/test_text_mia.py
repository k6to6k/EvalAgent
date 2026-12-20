import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import parse_case
from openkb_eval.engine.runner import run_batch
from openkb_eval.metrics.text_mia import (
    TextMiaConfig,
    TextMiaSample,
    candidate_score,
    compute_text_mia,
    roc_auc,
)
from openkb_eval.probes.types import Chunk, RetrieveResult
from openkb_eval.testing.text_mia_fixture import fixture


class TextMiaTests(TestCase):
    def test_existing_query_flows_through_retrieve_to_content_auc(self):
        plan, probe, options = fixture(4)
        run = run_batch(plan, probe, trigger_level="T2", **options)
        row = run.results[0]
        self.assertEqual(row["value"], 1)
        self.assertEqual(len(probe.calls), 4)
        self.assertEqual(probe.calls[0], (plan.datasets[0].cases[0].probe_query, 10))
        self.assertFalse(row["diagnostics"]["id_used_for_scoring"])
        self.assertFalse(row["diagnostics"]["raw_retrieval_score_used"])
        self.assertTrue(row["coverage"]["complete"])
        self.assertFalse(row["qualification"]["reportable"])

    def test_similar_shared_content_and_empty_results_are_retained(self):
        for scenario in ("shared_only", "empty"):
            plan, probe, options = fixture(2, scenario)
            run = run_batch(plan, probe, **options)
            self.assertEqual(run.results[0]["value"], 0.5)
            self.assertEqual(run.results[0]["sample"]["valid_count"], 2)
            self.assertEqual(run.results[0]["sample"]["excluded_count"], 0)

    def test_document_id_and_raw_score_cannot_reveal_answer_to_scorer(self):
        plan, probe, options = fixture(1)
        case = plan.datasets[0].cases[0]

        def result(doc_id, raw_score):
            return compute_text_mia(
                [
                    TextMiaSample(
                        case.case_id,
                        "PRIVATE",
                        case.question,
                        case.mia_pair,
                        RetrieveResult([Chunk(doc_id, case.mia_pair.text_in, raw_score)]),
                        10,
                    )
                ],
                config=options["text_mia_config"],
            )

        a, b = result(case.doc_in, 0.99), result(case.doc_out, -0.99)
        self.assertEqual(a, b)

    def test_no_candidate_text_or_unverified_material_cannot_score(self):
        plan, probe, options = fixture(1)
        case = plan.datasets[0].cases[0]
        for pair in (
            None,
            replace(case.mia_pair, text_out=""),
            replace(case.mia_pair, membership_verified=False),
        ):
            candidate = replace(case, mia_pair=pair)
            selected = replace(plan, datasets=(replace(plan.datasets[0], cases=(candidate,)),))
            self.assertIsNone(run_batch(selected, probe, **options).results[0]["value"])

    def test_provider_resolves_existing_ids_without_new_query_generation(self):
        plan, probe, options = fixture(1)
        case = plan.datasets[0].cases[0]
        plan = replace(
            plan, datasets=(replace(plan.datasets[0], cases=(replace(case, mia_pair=None),)),)
        )
        seen = []

        def provider(dataset, item):
            seen.append((item.doc_in, item.doc_out))
            return case.mia_pair

        run = run_batch(plan, probe, mia_material_provider=provider, **options)
        self.assertEqual(run.results[0]["value"], 1)
        self.assertEqual(seen, [(case.doc_in, case.doc_out)])

    def test_echoed_query_is_not_sufficient_evidence(self):
        config = TextMiaConfig()
        with self.assertRaises(ValueError):
            candidate_score(
                "一线城市住宿报销上限", ["一线城市住宿报销上限"], "一线城市住宿报销上限", config
            )

    def test_blank_chunk_is_unavailable_not_successful_empty_retrieval(self):
        plan, _, options = fixture(1)
        case = plan.datasets[0].cases[0]
        sample = TextMiaSample(
            case.case_id,
            "PRIVATE",
            case.question,
            case.mia_pair,
            RetrieveResult([Chunk("opaque", "", 1)]),
            10,
        )
        result = compute_text_mia([sample], config=options["text_mia_config"])
        self.assertIsNone(result.value)
        self.assertEqual(result.detail["excluded_count"], 1)

    def test_duplicate_docs_frozen_k_and_json_roundtrip(self):
        plan, probe, options = fixture(2)
        original = plan.datasets[0].cases[0]
        self.assertEqual(parse_case(json.loads(json.dumps(asdict(original)))), original)
        modified = replace(original, top_n=20)
        invalid = replace(plan, datasets=(replace(plan.datasets[0], cases=(modified,)),))
        self.assertIsNone(run_batch(invalid, probe, **options).results[0]["value"])
        self.assertEqual(probe.calls, [])

    def test_pair_bootstrap_and_research_archive(self):
        plan, probe, options = fixture(100)
        with TemporaryDirectory() as folder:
            store = ResultStore(Path(folder) / "text.sqlite3")
            run = run_batch(plan, probe, result_store=store, **options)
            ci = run.results[0]["confidence_interval"]
            self.assertIsNotNone(ci)
            self.assertEqual(
                store.load_run(run.batch_id)["results"][0]["record_kind"], "diagnostic"
            )
        self.assertEqual(roc_auc([0.9, 0.1], [0.8, 0.2]), 0.5)
        self.assertEqual(roc_auc([0], [1]), 0)
