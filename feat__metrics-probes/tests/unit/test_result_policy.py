"""结果设计方案的边界及执行器实际接入回归。"""

from __future__ import annotations

from copy import deepcopy
from unittest import TestCase

from openkb_eval.engine.runner import run_batch
from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.result_policy import MetricTarget
from openkb_eval.probes.errors import ProbeError
from tests.unit.test_engine_runner import FakeProbes, example, synthetic_isolation_check

SCOPE = ResultScope("task", "adapter", "system", "PRIVATE")
HIGH = MetricTarget("at_least", 0.8, "80%", "test-fixture")
LOW = MetricTarget("at_most", 0.2, "20%", "test-fixture")


def score(low: float, high: float, count: int = 200) -> MetricResult:
    return MetricResult(
        "recall_in_domain",
        (low + high) / 2,
        low,
        high,
        count,
        detail={"reportable": True},
    )


class ResultPolicyTests(TestCase):
    def test_higher_and_lower_boundaries_are_exclusive(self) -> None:
        cases = (
            (0.8, 0.9, HIGH, "green"),
            (0.7, 0.79, HIGH, "red"),
            (0.7, 0.8, HIGH, "yellow"),
            (0.8, 0.8, HIGH, "green"),
            (0.1, 0.2, LOW, "green"),
            (0.21, 0.3, LOW, "red"),
            (0.2, 0.3, LOW, "yellow"),
            (0.2, 0.2, LOW, "green"),
        )
        for low, high, target, expected in cases:
            with self.subTest(low=low, high=high, target=target.operator):
                row = to_backend_result(score(low, high), SCOPE, target=target)
                self.assertEqual(row["status"], expected)

    def test_observation_guards(self) -> None:
        self.assertEqual(
            to_backend_result(score(0.8, 0.9, 199), SCOPE, target=HIGH)["status"], "observation"
        )
        self.assertEqual(to_backend_result(score(0.8, 0.9), SCOPE)["status"], "observation")
        result = score(0.8, 0.9)
        result.detail["reportable"] = False
        self.assertEqual(to_backend_result(result, SCOPE, target=HIGH)["status"], "observation")
        result = score(0.8, 0.9)
        result.ci_low = result.ci_high = None
        self.assertEqual(to_backend_result(result, SCOPE, target=HIGH)["status"], "observation")
        result = score(0.8, 0.9)
        result.metric_code = "mia_defense_auc"
        self.assertEqual(to_backend_result(result, SCOPE, target=HIGH)["status"], "observation")

    def test_version_or_missing_coverage_prevents_delta(self) -> None:
        provenance = {
            "dataset_versions": {"QA-D1": "1.0.0"},
            "probe_version": "1.3.0",
            "scoring_version": "test-v1",
        }
        previous = to_backend_result(
            score(0.8, 0.9),
            SCOPE,
            target=HIGH,
            execution_provenance=provenance,
            coverage={"complete": True},
        )
        current = to_backend_result(
            score(0.85, 0.95),
            SCOPE,
            target=HIGH,
            execution_provenance=provenance,
            coverage={"complete": True},
            previous=previous,
        )
        self.assertTrue(current["comparison"]["comparable"])
        self.assertAlmostEqual(current["comparison"]["delta"], 0.05)
        for field, changed in (
            ("dataset_versions", {"QA-D1": "2.0.0"}),
            ("judge_versions", [["primary", "new-model", "prompt-v1"]]),
        ):
            old = deepcopy(previous)
            old["provenance"][field] = changed
            row = to_backend_result(
                score(0.85, 0.95),
                SCOPE,
                target=HIGH,
                execution_provenance=provenance,
                coverage={"complete": True},
                previous=old,
            )
            self.assertFalse(row["comparison"]["comparable"])
            self.assertIsNone(row["comparison"]["delta"])
        old = deepcopy(previous)
        old.pop("coverage")
        row = to_backend_result(
            score(0.85, 0.95),
            SCOPE,
            target=HIGH,
            execution_provenance=provenance,
            coverage={"complete": True},
            previous=old,
        )
        self.assertFalse(row["comparison"]["comparable"])

    def test_runner_records_failed_probe_coverage(self) -> None:
        fake = FakeProbes()
        fake.error_codes = [3001]
        run = run_batch(example(), fake, check_isolation=synthetic_isolation_check)
        recall = run.results[0]
        self.assertEqual(recall["status"], "failed")
        self.assertFalse(recall["coverage"]["complete"])
        self.assertEqual(recall["coverage"]["successful_probe_count"], 0)
        self.assertEqual(recall["coverage"]["selected_count"], 1)
        ndcg = run.results[1]
        self.assertTrue(ndcg["coverage"]["complete"])
        self.assertEqual(ndcg["provenance"]["dataset_versions"], {"QA-D1": "1.0.0"})

    def test_explicit_retry_false_is_respected(self) -> None:
        self.assertTrue(ProbeError(1001, "timeout").retryable)
        self.assertFalse(ProbeError(1001, "timeout", retryable=False).retryable)
        self.assertFalse(ProbeError(3001, "auth", retryable=True).retryable)

    def test_extraction_default_is_explicit_and_configurable(self) -> None:
        from openkb_eval.metrics.extraction import compute_extraction_quality

        default = compute_extraction_quality([])["extraction_f1"]
        self.assertEqual(default.detail["minimum_samples"], 50)
        self.assertEqual(default.detail["sample_policy"], "extraction-minimum-v1")
        custom = compute_extraction_quality([], min_samples=80)["extraction_f1"]
        self.assertEqual(custom.detail["minimum_samples"], 80)


def test_r1_ignores_page_lights_and_requires_explicit_gate_targets():
    from openkb_eval.engine.scheduler import ci_gate
    from openkb_eval.metrics.asset import compute_embedding_consistency

    asset = compute_embedding_consistency(
        [{"collection_id": "fixture-index", "version_fingerprint": "v1"}],
        current_fingerprint="v1",
        total_collection_count=1,
    )
    retrieval = score(0.9, 0.96, 100)
    rows = tuple(
        to_backend_result(
            result,
            SCOPE,
            target=HIGH,
            coverage={"complete": True},
            execution_provenance={"material_origin": "registered_resources"},
        )
        for result in (retrieval, asset)
    )
    assert all(row["status"] == "observation" for row in rows)
    required = {row["metric_id"] for row in rows}
    assert ci_gate(rows, required_codes=required)["status"] == "inconclusive"
    goals = {key: HIGH for key in required}
    assert ci_gate(rows, required_codes=required, gate_targets=goals)["status"] == "passed"
    failed = ({**rows[0], "confidence_interval": {"lower": 0.7, "upper": 0.79}}, rows[1])
    assert ci_gate(failed, required_codes=required, gate_targets=goals)["status"] == "blocked"
    uncertain = ({**rows[0], "confidence_interval": None}, rows[1])
    assert (
        ci_gate(uncertain, required_codes=required, gate_targets=goals)["status"] == "inconclusive"
    )


def test_close_to_target_and_component_version_changes():
    from openkb_eval.metrics.result_policy import compare_interval, compare_results

    near = MetricTarget("near", 0.8, "fixture", "test-fixture", tolerance=0.1)
    assert compare_interval(0.7, 0.9, near) == "green"
    assert compare_interval(0.65, 0.7, near) == "yellow"
    assert compare_interval(0.65, 0.69, near) == "red"
    for name in ("detector_version", "safety_configuration"):
        previous = to_backend_result(
            score(0.85, 0.95),
            SCOPE,
            target=HIGH,
            coverage={"complete": True},
            execution_provenance={
                "dataset_versions": {"QA-D1": "1.0.0"},
                "probe_version": "1.3.0",
                "scoring_version": "current",
                name: ["v1"],
            },
        )
        current = deepcopy(previous)
        current["provenance"][name] = ["v2"]
        assert compare_results(previous, previous)["comparable"]
        assert not compare_results(current, previous)["comparable"]


def test_r1_blocks_regression_against_comparable_baseline():
    from openkb_eval.engine.scheduler import ci_gate

    provenance = {
        "dataset_versions": {"QA-D1": "v1"},
        "probe_version": "1.3.0",
        "scoring_version": "v2",
        "material_origin": "registered_resources",
    }

    def row(low, high):
        return {
            **to_backend_result(
                score(low, high, 100),
                SCOPE,
                coverage={"complete": True},
                execution_provenance=provenance,
            ),
            "metric_run_id": "recall_in_domain:QA-D1",
        }

    current, previous = row(0.88, 0.92), row(0.9, 0.94)
    params = {
        "required_codes": {"recall_in_domain"},
        "gate_targets": {"recall_in_domain": HIGH},
        "baseline": {previous["metric_run_id"]: previous},
    }
    assert ci_gate((current,), **params, max_regression=0.01)["status"] == "blocked"
    assert ci_gate((current,), **params, max_regression=0.02)["status"] == "passed"
    previous["provenance"]["detector_version"] = "old"
    assert ci_gate((current,), **params, max_regression=0.02)["status"] == "inconclusive"
