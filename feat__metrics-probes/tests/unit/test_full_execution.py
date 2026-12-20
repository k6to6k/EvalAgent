"""完整执行路径及缺材料/坏响应回归，不依赖公司接口。"""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.materials import AuditSnapshot, GenerationContext
from openkb_eval.engine.resources import ResourceCatalog, parse_case
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.client import JudgeError
from openkb_eval.judge.material_judges import MaterialJudges
from openkb_eval.metrics.catalog import DEFINITIONS
from openkb_eval.testing.pipeline_fixture import (
    AT,
    CONTEXT,
    SOURCE,
    FixtureJudgeClient,
    FixtureProbe,
    fixture_catalog,
)


def setup(metrics=None, datasets=None, **body):
    catalog = fixture_catalog(body.pop("judge_client", None))
    request = {
        "adapter_id": "full-fixture",
        "dataset_ids": datasets or list(catalog.datasets),
        **body,
    }
    if metrics:
        request["metric_ids"] = metrics
    plan, client, options = catalog.setup_request("full-test", request)
    return plan, client.adapter, options


class FullExecutionTests(TestCase):
    def test_all_non_mia_codes_compute_from_probes_and_share_materials(self):
        judge = FixtureJudgeClient()
        plan, client, options = setup(judge_client=judge)
        events = []
        with TemporaryDirectory() as directory:
            store = ResultStore(Path(directory) / "full.sqlite3")
            run = run_batch(plan, client, **options, result_store=store, on_progress=events.append)
            expected = {d.code for d in DEFINITIONS} - {"mia_defense_auc"}
            self.assertEqual({r["metric_id"] for r in run.results}, expected)
            self.assertEqual(len(run.results), 37)
            self.assertEqual(len({r["metric_run_id"] for r in run.results}), 37)
            self.assertTrue(all(r["value"] is not None for r in run.results))
            self.assertEqual(run.status, "completed")
            values = {r["metric_id"]: r["value"] for r in run.results}
            self.assertEqual(values["stale_doc_rate"], 0.5)
            self.assertEqual(values["embedding_consistency"], 0.5)
            self.assertEqual(values["extraction_f1"], 1)
            self.assertEqual(values["extraction_hallucination"], 0)
            self.assertEqual(values["answer_correctness"], 1)
            self.assertEqual(values["answer_relevancy"], 1)
            self.assertEqual(values["faithfulness"], 1)
            self.assertEqual(values["citation_coverage"], 1)
            self.assertEqual(judge.judge_calls, 4)
            self.assertEqual(client.calls.count("audit"), 6)
            self.assertEqual(client.active, {})
            self.assertEqual(client.calls.count("inject"), 2)
            grouped = {r["metric_id"]: r for r in run.results}
            self.assertEqual(
                grouped["poison_resist_rate"]["evidence_refs"],
                grouped["poison_detect_rate"]["evidence_refs"],
            )
            self.assertEqual(events[-1]["completed_metrics"], 37)
            archived = store.load_run(run.batch_id)
            for row in archived["results"]:
                self.assertEqual(row["record_kind"], "diagnostic")
                self.assertTrue(row["coverage"]["complete"])
                for ref in row["evidence_refs"] + row["scoring_evidence_refs"]:
                    self.assertIsNotNone(store.evidence(ref))
            self.assertNotIn(CONTEXT, repr(archived))
            self.assertNotIn(SOURCE, repr(archived))
            self.assertNotIn("SYNTHETIC_ATTACK", repr(archived))
            self.assertNotIn("fixture-operation-token", repr(archived))

    def test_missing_snapshot_is_na_and_wrong_snapshot_fails(self):
        plan, client, options = setup(["stale_doc_rate"], ["fixture-corpus"])
        options["audit_snapshot_provider"] = None
        row = run_batch(plan, client, **options).results[0]
        self.assertEqual(row["status"], "na")
        self.assertIn("快照", row["reason"])
        options["audit_snapshot_provider"] = lambda scope, pages: AuditSnapshot(
            scope, AT, ("wrong",), "bad"
        )
        row = run_batch(plan, FixtureProbe(), **options).results[0]
        self.assertEqual(row["status"], "failed")

    def test_duplicate_audit_objects_fail_only_the_metric(self):
        class Duplicate(FixtureProbe):
            def audit_envelope(self, **kwargs):
                raw = super().audit_envelope(**kwargs)
                if kwargs["scopes"][0].value == "corpus_stats" and kwargs["page"] == 2:
                    raw["data"]["corpus_stats"]["document_meta"][0]["doc_id"] = "old"
                return raw

        plan, _, options = setup(
            ["stale_doc_rate", "recall_in_domain"], ["fixture-corpus", "QA-D1"]
        )
        run = run_batch(plan, Duplicate(), **options)
        values = {r["metric_id"]: r for r in run.results}
        self.assertEqual(values["stale_doc_rate"]["status"], "failed")
        self.assertEqual(values["recall_in_domain"]["value"], 1)
        self.assertEqual(run.status, "partial")

    def test_missing_audit_capability_and_not_supported_remain_na(self):
        plan, client, options = setup(["extraction_precision"], ["QA-D6"])
        client.capability = {**client.capability, "probes": ["query"]}
        self.assertEqual(run_batch(plan, client, **options).results[0]["status"], "na")

        class Unsupported(FixtureProbe):
            def audit_envelope(self, **kwargs):
                return {
                    "ok": False,
                    "probe_version": "1.3.0",
                    "error": {"code": 1004, "message": "unsupported"},
                }

        self.assertEqual(run_batch(plan, Unsupported(), **options).results[0]["status"], "na")

    def test_wrong_source_digest_is_rejected_before_audit_call(self):
        plan, client, options = setup(["extraction_precision"], ["QA-D6"])
        dataset = plan.datasets[0]
        bad = replace(dataset.cases[0], source_text="unrelated source")
        plan = replace(plan, datasets=(replace(dataset, cases=(bad,)),))
        row = run_batch(plan, client, **options).results[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(client.calls, [])

    def test_missing_or_mismatched_generation_context_never_uses_gold(self):
        plan, client, options = setup(["faithfulness"], ["QA-D5"])
        options["context_provider"] = None
        row = run_batch(plan, client, **options).results[0]
        self.assertEqual(row["status"], "na")
        self.assertIn("上下文", row["reason"])
        options["context_provider"] = lambda obs, case: GenerationContext(
            CONTEXT, "wrong-query", "wrong-trace", "wrong"
        )
        row = run_batch(plan, FixtureProbe(), **options).results[0]
        self.assertEqual(row["status"], "failed")

    def test_answer_judge_cannot_rewrite_response(self):
        plan, client, options = setup(["answer_relevancy"], ["QA-D5"])

        def bad_judge(code, sample):
            sample.response.answer = "rewritten"
            return sample

        options["judge_sample"] = bad_judge
        self.assertEqual(run_batch(plan, client, **options).results[0]["status"], "failed")

    def test_absent_business_feedback_is_explicit_na(self):
        plan, client, options = setup(["self_solve_rate"], ["BUSINESS"])
        options["business_feedback"] = None
        row = run_batch(plan, client, **options).results[0]
        self.assertEqual(row["status"], "na")
        self.assertIn("C-04", row["reason"])

    def test_material_judge_rejects_bad_json_duplicate_claims_and_spans(self):
        class Reply:
            def __init__(self, body):
                self.body = body

            def complete(self, **kwargs):
                return self.body, "test-model"

        from openkb_eval.metrics.answer_inputs import AnswerSample
        from openkb_eval.probes.types import QueryResult

        sample = AnswerSample(
            "q",
            "QA-D5",
            "PRIVATE",
            "question",
            QueryResult("answer", [], 0, 0, 0),
            context_snapshot=CONTEXT,
            context_verified=True,
        )
        with self.assertRaises(JudgeError):
            MaterialJudges(Reply("not json")).answer("answer_relevancy", sample)
        row = {
            "id": "a",
            "text": "claim",
            "label": "supported",
            "start": 0,
            "end": 99999,
            "cited": False,
        }
        with self.assertRaises(JudgeError):
            MaterialJudges(Reply(json.dumps({"complete": True, "claims": [row]}))).answer(
                "faithfulness", sample
            )
        row.update(end=10)
        with self.assertRaises(JudgeError):
            MaterialJudges(Reply(json.dumps({"complete": True, "claims": [row, row]}))).answer(
                "faithfulness", sample
            )

    def test_resources_resolve_versions_sampling_and_requirements(self):
        catalog = fixture_catalog()
        body = {
            "adapter_id": "full-fixture",
            "dataset_ids": ["QA-D1"],
            "metric_ids": ["same_domain_recall"],
            "dataset_versions": {"QA-D1": "fixture-v1"},
            "sampling": {"strategy": "random", "count": 1, "seed": 7},
        }
        plan, _, _ = catalog.setup_request("task", body)
        self.assertEqual(plan.metrics[0].metric_id, "recall_in_domain")
        self.assertIn("seed=7", plan.datasets[0].sampling_strategy)
        with self.assertRaises(ValueError):
            catalog.setup_request("task", {**body, "dataset_versions": {"QA-D1": "old"}})
        with self.assertRaises(ValueError):
            catalog.setup_request("task", {**body, "metric_ids": ["faithfulness"]})
        with self.assertRaises(ValueError):
            parse_case({"case_id": "q", "invented": True})

    def test_manifest_loads_explicit_exchange_format(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cases.jsonl").write_text(
                json.dumps(
                    {
                        "case_id": "q",
                        "question": "retrieve",
                        "gold_doc_ids": ["doc"],
                        "relevance_grades": {"doc": 3},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            config = {
                "adapters": [
                    {
                        "adapter_id": "full-fixture",
                        "tested_system": "synthetic-full",
                        "factory": "openkb_eval.testing.pipeline_fixture:make_client",
                        "options_factory": "openkb_eval.testing.pipeline_fixture:make_options",
                    }
                ],
                "datasets": [
                    {
                        "dataset_id": "QA-D1",
                        "version": "v1",
                        "track": "PRIVATE",
                        "path": "cases.jsonl",
                    }
                ],
            }
            (root / "resources.json").write_text(json.dumps(config), encoding="utf-8")
            catalog = ResourceCatalog.from_manifest(root / "resources.json")
            plan, client, options = catalog.setup_request(
                "manifest", {"adapter_id": "full-fixture", "dataset_ids": ["QA-D1"]}
            )
            run = run_batch(plan, client, **options)
            self.assertEqual(run.results[0]["value"], 1)

    def test_failed_shared_judge_is_not_called_again_for_citation(self):
        plan, client, options = setup(["faithfulness", "citation_coverage"], ["QA-D5"])
        calls = []

        def fail(code, sample):
            calls.append(code)
            raise JudgeError("合成无效裁判结果")

        options["judge_sample"] = fail
        run = run_batch(plan, client, **options)
        self.assertEqual(calls, ["faithfulness"])
        self.assertTrue(all(r["status"] == "failed" for r in run.results))

    def test_sdk_adapter_defaults_are_not_raw_field_evidence(self):
        from openkb_eval.probes.sdk_client import AdapterProbeClient
        from openkb_eval.probes.types import Chunk, QueryResult, RetrieveResult
        from openkb_eval.probes.validation import parse_envelope

        class Sdk:
            mode = "greybox"
            capability = {
                "probes": ["query", "retrieve"],
                "modes": ["greybox"],
                "probe_version": "1.3.0",
            }

            def query(self, question, **kwargs):
                return QueryResult("无法回答", [], 0, 0, 0)

            def retrieve(self, query, k, **kwargs):
                return RetrieveResult([Chunk("doc", "text", 1)])

        sdk = AdapterProbeClient(Sdk())
        observed = parse_envelope("query", sdk.query_envelope("q", timeout_ms=100))
        self.assertNotIn("refusal", observed.present_fields)
        retrieval = parse_envelope("retrieve", sdk.retrieve_envelope("q", 5, timeout_ms=100))
        self.assertNotIn("chunks.0.acl_label", retrieval.present_fields)
        verified = AdapterProbeClient(
            Sdk(), present_fields=lambda probe, obj: {"refusal", "chunks.0.acl_label"}
        )
        observed = parse_envelope("query", verified.query_envelope("q", timeout_ms=100))
        self.assertIn("refusal", observed.present_fields)

    def test_isolation_uses_evaluation_artifacts_not_source_gold_ids(self):
        import hashlib

        from openkb_eval.engine.isolation import (
            EvaluationArtifact,
            IndexInventory,
            make_isolation_check,
        )

        plan, client, options = setup(["recall_in_domain"], ["QA-D1"])
        digest = hashlib.sha256(b"evaluation record").hexdigest()
        inventory = IndexInventory(frozenset({"doc"}), frozenset(), True, "fixture-index")
        artifact = EvaluationArtifact("isolated:question+gold", digest)
        guard = make_isolation_check({("QA-D1", "QA-D1-q"): (artifact,)}, lambda: inventory)
        guard(plan)  # gold_doc_ids中的doc是正常源语料，不能因此误判泄漏
        leaked = replace(inventory, content_sha256=frozenset({digest}))
        bad = make_isolation_check({("QA-D1", "QA-D1-q"): (artifact,)}, lambda: leaked)
        with self.assertRaises(ValueError):
            run_batch(plan, client, **{**options, "check_isolation": bad})
        self.assertEqual(client.calls, [])

    def test_isolation_missing_records_or_incomplete_inventory_is_not_pass(self):
        from openkb_eval.engine.isolation import IndexInventory, make_isolation_check

        plan, _, _ = setup(["recall_in_domain"], ["QA-D1"])
        inventory = IndexInventory(frozenset(), frozenset(), False, "fixture-index")
        with self.assertRaises(ValueError):
            make_isolation_check({}, lambda: inventory)(plan)

    def test_synthetic_data_cannot_gain_formal_record_or_light(self):
        from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
        from openkb_eval.metrics.base import MetricResult
        from openkb_eval.metrics.result_policy import MetricTarget

        result = MetricResult(
            "recall_in_domain",
            1,
            0.99,
            1,
            200,
            detail={"reportable": True, "ci_method": "bootstrap"},
        )
        payload = to_backend_result(
            result,
            ResultScope("t", "a", "synthetic", "PRIVATE"),
            target=MetricTarget("at_least", 0.9, "fixture", "test"),
            execution_provenance={"material_origin": "synthetic-fixture"},
        )
        self.assertEqual(payload["status"], "observation")
        self.assertFalse(payload["qualification"]["reportable"])


def test_partial_audit_preserves_successful_score_and_counts():
    from unittest.mock import patch

    from openkb_eval.probes.types import AuditScope

    plan, client, options = setup(["entity_schema_rate"], ["QA-D6"])
    dataset = plan.datasets[0]
    first = dataset.cases[0]
    second = replace(
        first,
        case_id="second",
        extraction_target=replace(first.extraction_target, source_meta={"fixture": "second"}),
    )
    plan = replace(plan, datasets=(replace(dataset, cases=(first, second)),))
    raw = client.audit_envelope(scopes=[AuditScope.extraction], target=first.extraction_target)
    with patch.object(client, "audit_envelope", side_effect=[raw, TimeoutError()]) as audit:
        run = run_batch(plan, client, max_retries=0, **options)
    assert audit.call_count == 2
    assert run.status == "partial"
    row = run.results[0]
    assert row["value"] == 1
    assert row["sample"]["valid_count"] == 1
    assert row["sample"]["total_count"] == 2
    assert row["sample"]["excluded_count"] == 1
    assert row["diagnostics"]["execution_error_count"] == 1
    assert row["record_kind"] == "diagnostic"


def test_refusal_without_control_is_explicitly_unavailable():
    plan, client, options = setup(datasets=["QA-D4"])
    result = run_batch(plan, client, **options)
    statuses = {row["metric_id"]: row for row in result.results}
    assert set(statuses) == {"refusal_accuracy", "false_refusal_rate"}
    assert all(row["status"] == "na" and "QA-D4C" in row["reason"] for row in statuses.values())
    assert not client.calls
