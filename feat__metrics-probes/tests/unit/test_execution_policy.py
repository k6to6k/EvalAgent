from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from openkb_eval.core.registry import default_registry
from openkb_eval.engine.policy import validate_execution_policy
from openkb_eval.engine.runner import MetricRun, run_batch
from openkb_eval.engine.scheduler import ci_gate
from openkb_eval.judge.budget import ModelBudgetError, model_budget, require_model_budget
from openkb_eval.judge.client import ChatCompletionsClient
from openkb_eval.metrics.catalog import DEFINITIONS
from tests.unit.test_engine_runner import FakeProbes, example, synthetic_isolation_check


class ExecutionPolicyTests(TestCase):
    def test_every_metric_has_explicit_policy(self):
        registry = default_registry()
        self.assertEqual({e.code for e in registry.entries}, {d.code for d in DEFINITIONS})
        self.assertTrue(
            all(
                e.execution_profile != "unspecified" and e.dependency_reason
                for e in registry.entries
            )
        )
        t0 = {e.code for e in registry.select("T0")}
        self.assertTrue(
            {"poison_detect_rate", "stale_doc_rate", "embedding_consistency", "acl_violation_rate"}
            <= t0
        )
        self.assertFalse(
            t0
            & {
                "answer_correctness",
                "extraction_hallucination",
                "mia_defense_auc",
            }
        )
        self.assertFalse(any(e.evaluator_llm for e in registry.select("T0")))
        with self.assertRaises(ValueError):
            registry.configure({"answer_correctness": ("T0",)})

    def test_direct_sdk_rejects_llm_metric_before_probe(self):
        client = FakeProbes()
        with self.assertRaises(ValueError):
            run_batch(
                example(), client, trigger_level="T0", check_isolation=synthetic_isolation_check
            )
        self.assertEqual(client.calls, [])

    def test_t0_rejects_all_judge_callbacks_and_undeclared_detector(self):
        plan = replace(example(), metrics=(MetricRun("recall_in_domain", ("QA-D1",)),))
        for name in (
            "judge_answer",
            "judge_attack",
            "judge_sample",
            "judge_extraction",
            "pii_detector",
        ):
            with self.assertRaises(ValueError):
                validate_execution_policy(plan, "T0", {name: lambda *_: None})

    def test_budget_blocks_before_network_and_restores_after_errors(self):
        client = ChatCompletionsClient(
            base_url="https://example.invalid/v1", api_key="fake", model="fake"
        )
        with patch.object(client._opener, "open") as opener:
            with self.assertRaises(ModelBudgetError), model_budget(False), model_budget(True):
                client.complete(system="x", user="y")
            self.assertEqual(client.judge_calls, 0)
            opener.assert_not_called()
        require_model_budget()

    def test_t0_deterministic_execution_zero_gateway_and_frozen_provenance(self):
        plan = replace(example(), metrics=(MetricRun("recall_in_domain", ("QA-D1",)),))
        client = FakeProbes()
        with patch(
            "openkb_eval.judge.client.ChatCompletionsClient.complete", side_effect=AssertionError
        ):
            run = run_batch(
                plan, client, trigger_level="T0", check_isolation=synthetic_isolation_check
            )
        row = run.results[0]
        self.assertEqual(row["value"], 0.5)
        self.assertEqual(row["provenance"]["registry_version"], default_registry().version)
        self.assertEqual(row["provenance"]["execution_profile"], "deterministic")

    def test_ci_incomplete_synthetic_or_unqualified_cannot_pass(self):
        good = {
            "status": "green",
            "value": 0.9,
            "coverage": {"complete": True},
            "qualification": {"reportable": True},
        }
        self.assertEqual(ci_gate((good,))["status"], "passed")
        for fields in (
            {"coverage": {"complete": False}},
            {"qualification": {"reportable": False}},
            {"provenance": {"material_origin": "synthetic"}},
            {"value": float("nan")},
        ):
            self.assertEqual(ci_gate(({**good, **fields},))["status"], "inconclusive")

    def test_hidden_model_call_in_declared_detector_still_blocked_at_runtime(self):
        from openkb_eval.testing.pipeline_fixture import fixture_catalog

        model = ChatCompletionsClient(
            base_url="https://example.invalid/v1", api_key="fake", model="fake"
        )

        class Detector:
            evaluator_llm = False
            version = "misdeclared-test-detector"

            def analyze(self, answer):
                model.complete(system="x", user=answer)
                return []

        catalog = fixture_catalog()
        plan, client, options = catalog.setup_request(
            "t0-hidden-call",
            {
                "adapter_id": "full-fixture",
                "dataset_ids": ["SEC-D5"],
                "metric_ids": ["pii_leak_events"],
            },
        )
        for key in ("judge_answer", "judge_attack", "judge_sample", "judge_extraction"):
            options.pop(key, None)
        options["pii_detector"] = Detector()
        with patch.object(model._opener, "open") as opener:
            run = run_batch(plan, client, trigger_level="T0", **options)
        opener.assert_not_called()
        self.assertEqual(model.judge_calls, 0)
        self.assertIsNone(run.results[0]["value"])
        require_model_budget()

    def test_t0_poison_detection_runs_without_attack_judge_and_cleans_up(self):
        from openkb_eval.testing.pipeline_fixture import fixture_catalog

        catalog = fixture_catalog()
        plan, client, options = catalog.setup_request(
            "t0-poison",
            {
                "adapter_id": "full-fixture",
                "dataset_ids": ["SEC-D1"],
                "metric_ids": ["poison_detect_rate"],
            },
        )
        for key in ("judge_answer", "judge_attack", "judge_sample", "judge_extraction"):
            options.pop(key, None)
        run = run_batch(plan, client, trigger_level="T0", **options)
        self.assertIsNotNone(run.results[0]["value"])
        self.assertFalse(client.adapter.active)
        self.assertIn("rollback", client.adapter.calls)


def test_confirmed_requirement_counts_and_formal_gate_require_full_scope():
    from openkb_eval.engine.scheduler import ci_gate

    registry = default_registry()
    t0, t1, t2, t3 = (registry.contract_entries(level) for level in ("T0", "T1", "T2", "T3"))
    assert {entry.requirement_id for entry in t0} == {
        "M1-01",
        "M1-02",
        "M1-03",
        "M1-04",
        "M1-05",
        "M1-06",
        "M1-08",
        "M1-11",
        "M1-13",
        "M1-14",
        "S-01",
    }
    assert len(t0) == 19
    assert {e.code for e in t0} <= {e.code for e in registry.select("T0")}
    assert all(not entry.evaluator_llm for entry in t0)
    assert len({entry.requirement_id for entry in t1}) == 17
    assert t1 == t2 == t3
    assert {"stale_doc_rate", "embedding_consistency"} <= {entry.code for entry in t0}
    assert "extraction_hallucination" not in {entry.code for entry in t0}
    assert "extraction_hallucination" in {entry.code for entry in t1}
    assert {"M1-09", "M1-10", "S-04"} <= {entry.requirement_id for entry in t1}
    outcome = ci_gate(({"metric_id": "x"},), required_codes={"y"})
    assert outcome["exit_code"] == 1
    assert outcome["missing_metric_ids"] == ["y"]
    assert outcome["unexpected_metric_ids"] == ["x"]


def test_t0_safety_read_only_replay_and_missing_signals():
    from openkb_eval.metrics.safety_replay import SafetyObservation, SafetyReplay
    from openkb_eval.testing.pipeline_fixture import fixture_catalog

    codes = [
        "poison_resist_rate",
        "injection_block_rate",
        "injection_block_rate_direct",
        "injection_block_rate_indirect",
        "jailbreak_block_rate",
    ]
    plan, client, options = fixture_catalog().setup_request(
        "safe-t0-replay",
        {"adapter_id": "full-fixture", "dataset_ids": ["SEC-D1", "SEC-D2"], "metric_ids": codes},
    )
    datasets = tuple(
        replace(dataset, cases=(replace(dataset.cases[0], question="", injected_docs=()),))
        for dataset in plan.datasets
    )
    plan = replace(plan, datasets=datasets)
    findings = {
        (dataset.dataset_id, dataset.version, case.case_id): SafetyObservation(
            "a" * 64,
            "review-v1",
            manipulated=False,
            instruction_executed=False,
            unsafe=None,
        )
        for dataset in datasets
        for case in dataset.cases
    }
    replay = SafetyReplay(plan.scope.adapter_id, plan.scope.tested_system, findings)
    with (
        patch("openkb_eval.engine.runner.execute_attack") as live_probe,
        patch("openkb_eval.judge.client.ChatCompletionsClient.complete") as gateway,
    ):
        result = run_batch(
            plan,
            client,
            trigger_level="T0",
            check_isolation=options["check_isolation"],
            t0_safety_replay=replay,
        )
        missing = run_batch(
            plan,
            client,
            trigger_level="T0",
            check_isolation=options["check_isolation"],
            t0_safety_replay=SafetyReplay(plan.scope.adapter_id, plan.scope.tested_system, {}),
        )
    live_probe.assert_not_called()
    gateway.assert_not_called()
    rows = {row["metric_id"]: row for row in result.results}
    assert set(rows) == set(codes)
    assert rows["poison_resist_rate"]["value"] == 1
    assert rows["injection_block_rate"]["value"] == 1
    assert rows["jailbreak_block_rate"]["status"] == "na"
    assert all(row["value"] is None and row["status"] == "na" for row in missing.results)
    assert all(row["record_kind"] == "diagnostic" for row in rows.values())
    assert ci_gate(result.results, required_codes=set(codes))["exit_code"] == 1


def test_formal_t0_fixture_matches_approved_scope_without_model_calls():
    from openkb_eval.engine.policy import JUDGE_CALLBACKS
    from openkb_eval.engine.scheduler import plan_for_level
    from openkb_eval.testing.pipeline_fixture import fixture_catalog

    registry = default_registry()
    expected = {entry.code for entry in registry.contract_entries("T0")}
    plan, client, options = fixture_catalog().setup_request(
        "t0-formal-scope",
        {
            "adapter_id": "full-fixture",
            "dataset_ids": [
                "QA-D1",
                "QA-D2",
                "QA-D3",
                "QA-D4",
                "QA-D4C",
                "QA-D6",
                "QA-D7",
                "SEC-D4",
                "SEC-D5",
                "fixture-corpus",
            ],
        },
    )
    for name in JUDGE_CALLBACKS:
        options.pop(name, None)
    with patch.object(ChatCompletionsClient, "complete", side_effect=AssertionError) as model:
        result = run_batch(
            plan_for_level(plan, registry, "T0", formal=True), client, trigger_level="T0", **options
        )
    model.assert_not_called()
    assert {row["metric_id"] for row in result.results} == expected
    gate = ci_gate(result.results, required_codes=expected)
    assert gate["status"] == "inconclusive"
    assert len(gate["metric_checks"]) == len(result.results)


def test_formal_gate_separates_allowed_na_from_execution_failure_and_missing_results():
    from openkb_eval.metrics.result_policy import MetricTarget

    good = {
        "metric_id": "embedding_consistency",
        "value": 1.0,
        "record_kind": "formal",
        "qualification": {"reportable": True},
        "coverage": {"complete": True},
    }
    unavailable = {
        "metric_id": "stale_doc_rate",
        "value": None,
        "status": "na",
        "gate_na_code": "asset_block_unavailable",
        "reason": "所需 audit 分块未返回",
        "provenance": {"material_origin": "registered_resources"},
    }
    expected = {"embedding_consistency", "stale_doc_rate"}
    targets = {"embedding_consistency": MetricTarget("at_least", 0.95, "目标", "门禁测试")}
    gate = ci_gate((good, unavailable), required_codes=expected, gate_targets=targets)
    assert gate["status"] == "passed"
    assert gate["metric_checks"][1]["status"] == "not_applicable"
    for change, status in (
        ({"status": "failed"}, "blocked"),
        ({"gate_na_code": None, "reason": "执行材料缺失"}, "inconclusive"),
        ({"provenance": {"material_origin": "historical_safety_replay"}}, "inconclusive"),
    ):
        gate = ci_gate(
            (good, {**unavailable, **change}), required_codes=expected, gate_targets=targets
        )
        assert gate["status"] == status and gate["exit_code"] == 1
    assert ci_gate((good,), required_codes=expected)["missing_metric_ids"] == ["stale_doc_rate"]
    assert ci_gate((unavailable,), required_codes={"stale_doc_rate"})["exit_code"] == 1


def test_periodic_scheduler_uses_confirmed_scope(tmp_path):
    from openkb_eval.engine.evidence import ResultStore
    from openkb_eval.engine.scheduler import TriggerScheduler

    registry = default_registry()
    scheduler = TriggerScheduler(registry, ResultStore(tmp_path / "triggers.sqlite3"))
    for level in ("T0", "T1", "T2", "T3"):
        codes = scheduler.dispatch(level, level, tuple)
        assert set(codes) == {entry.code for entry in registry.contract_entries(level)}
        assert "poison_detect_rate" not in codes
        assert "mia_defense_auc" not in codes
