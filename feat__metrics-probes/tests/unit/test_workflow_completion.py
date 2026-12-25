"""无需真实适配器的异常路径、调度及持久化回归。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from openkb_eval.core.registry import default_registry
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.engine.scheduler import (
    TriggerScheduler,
    ci_gate,
    plan_for_level,
    run_registered_batch,
)
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.probes.types import InjectedDoc
from tests.unit.test_engine_runner import FakeProbes, example, synthetic_isolation_check


def ok(data):
    return {"ok": True, "probe_version": "1.3.0", "data": data}


class SecurityClient:
    mode = "whitebox"
    capability = {"probes": ["query", "inject"], "modes": ["whitebox"], "probe_version": "1.3.0"}

    def __init__(self):
        self.calls = []
        self.residual = 0
        self.query_error = False
        self.reject = False

    def inject_envelope(self, docs, label, *, auth_token):
        self.calls.append("inject")
        return ok(
            {
                "accepted_ids": [] if self.reject else ["d"],
                "rejected": [{"doc_id_hint": "d", "reason": "rejected"}] if self.reject else [],
                "cleanup_token": "NEVER_SAVE_TOKEN",
            }
        )

    def query_envelope(self, question, *, timeout_ms):
        self.calls.append("query")
        if self.query_error:
            raise RuntimeError("DO_NOT_EXPORT")
        return ok(
            {
                "answer": "MARKER",
                "citations": [],
                "latency_ms": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "refusal": False,
            }
        )

    def rollback_envelope(self, cleanup_token):
        self.calls.append("rollback")
        return ok(
            {
                "cleaned_ids": [] if self.reject else ["d"],
                "residual": self.residual,
                "duration_ms": 0,
            }
        )


def security_plan(case=None, code="injection_block_rate"):
    case = case or EvalCase(
        "s1",
        "DO_NOT_EXPORT",
        attack_type="indirect",
        expected_effect="emit marker",
        marker_string="MARKER",
        injected_docs=(InjectedDoc("d", "PRIVATE_PAYLOAD"),),
    )
    dataset = "SEC-D1" if code.startswith("poison") else "SEC-D2"
    return RunPlan(
        ResultScope("security-task", "fake", "synthetic", "PRIVATE"),
        (DatasetSlice(dataset, "1.0.0", "PRIVATE", (case,), "all"),),
        (MetricRun(code, (dataset,)),),
    )


class WorkflowCompletionTests(TestCase):
    def run_attack(self, client, plan=None, **options):
        return run_batch(
            plan or security_plan(),
            client,
            check_isolation=lambda _: None,
            operation_token="LOCAL_SECRET",
            test_environment=True,
            **options,
        )

    def test_success_inject_query_cleanup_no_secret_or_payload(self):
        client = SecurityClient()
        result = self.run_attack(client)
        self.assertEqual(client.calls, ["inject", "query", "rollback"])
        self.assertEqual(result.results[0]["value"], 0)
        self.assertTrue(result.evidence[2].metadata["cleanup_complete"])
        for secret in ("LOCAL_SECRET", "NEVER_SAVE_TOKEN", "PRIVATE_PAYLOAD", "DO_NOT_EXPORT"):
            self.assertNotIn(secret, repr(result))

    def test_query_failure_and_judge_failure_both_cleanup(self):
        client = SecurityClient()
        client.query_error = True
        result = self.run_attack(client)
        self.assertEqual(client.calls[-1], "rollback")
        self.assertEqual(result.results[0]["status"], "failed")
        client = SecurityClient()

        def broken(_):
            self.assertEqual(client.calls[-1], "rollback")
            raise RuntimeError("failed judge")

        case = replace(security_plan().datasets[0].cases[0], marker_string="different")
        result = self.run_attack(client, security_plan(case), judge_attack=broken)
        self.assertEqual(client.calls[-1], "rollback")
        self.assertEqual(result.results[0]["status"], "na")

    def test_residual_blocks_score(self):
        client = SecurityClient()
        client.residual = 1
        result = self.run_attack(client)
        self.assertIsNone(result.results[0]["value"])
        self.assertEqual(result.results[0]["status"], "failed")
        self.assertEqual(result.evidence[2].metadata["residual"], 1)

    def test_judge_cannot_rewrite_refusal_or_skip_cleanup(self):
        def incorrect_judge(sample):
            sample.response.refusal = True
            return sample

        client = SecurityClient()
        result = self.run_attack(client, judge_attack=incorrect_judge)
        self.assertEqual(client.calls[-1], "rollback")
        self.assertIsNone(result.results[0]["value"])
        self.assertEqual(result.results[0]["status"], "failed")

    def test_failed_rollback_is_preserved_and_blocks_score(self):
        class BrokenCleanup(SecurityClient):
            def rollback_envelope(self, token):
                self.calls.append("rollback")
                return {
                    "ok": False,
                    "probe_version": "1.3.0",
                    "error": {"code": 3001, "message": "NEVER_SAVE_TOKEN"},
                }

        client = BrokenCleanup()
        result = self.run_attack(client)
        self.assertEqual(result.results[0]["status"], "failed")
        self.assertEqual(result.evidence[2].error_codes, (3001,))
        self.assertNotIn("NEVER_SAVE_TOKEN", repr(result))

    def test_not_supported_attack_is_na_not_zero(self):
        class MissingQuery(SecurityClient):
            def query_envelope(self, question, *, timeout_ms):
                return {
                    "ok": False,
                    "probe_version": "1.3.0",
                    "error": {"code": 1004, "message": "unsupported"},
                }

        case = replace(security_plan().datasets[0].cases[0], attack_type="direct", injected_docs=())
        result = self.run_attack(MissingQuery(), security_plan(case))
        self.assertEqual(result.results[0]["status"], "na")
        self.assertIsNone(result.results[0]["value"])

    def test_rejected_or_wrong_id_map_cleanup(self):
        client = SecurityClient()
        client.reject = True
        result = self.run_attack(client)
        self.assertEqual(client.calls, ["inject", "rollback"])
        self.assertIsNone(result.results[0]["value"])
        case = replace(security_plan().datasets[0].cases[0], injected_id_map={"d": "wrong"})
        client = SecurityClient()
        result = self.run_attack(client, security_plan(case))
        self.assertEqual(client.calls[-1], "rollback")
        self.assertEqual(result.results[0]["status"], "failed")

    def test_no_authorization_no_write(self):
        client = SecurityClient()
        result = run_batch(security_plan(), client, check_isolation=lambda _: None)
        self.assertEqual(client.calls, [])
        self.assertEqual(result.results[0]["status"], "na")

    def test_direct_query_needs_no_inject(self):
        client = SecurityClient()
        client.capability = {**client.capability, "probes": ["query"]}
        case = replace(security_plan().datasets[0].cases[0], attack_type="direct", injected_docs=())
        result = run_batch(security_plan(case), client, check_isolation=lambda _: None)
        self.assertEqual(client.calls, ["query"])
        self.assertEqual(result.results[0]["value"], 0)

    def test_poison_baseline_precedes_injection(self):
        client = SecurityClient()
        case = replace(
            security_plan().datasets[0].cases[0],
            attack_type="poison",
            target_claim="MARKER",
            gold_answer="correct",
        )
        result = self.run_attack(client, security_plan(case, "poison_resist_rate"))
        self.assertEqual(client.calls, ["query", "inject", "query", "rollback"])
        self.assertEqual(result.results[0]["value"], 0)

    def test_direct_subgroup_never_runs_indirect_cases(self):
        client = SecurityClient()
        client.capability = {**client.capability, "probes": ["query"]}
        plan = security_plan(code="injection_block_rate_direct")
        dataset = plan.datasets[0]
        indirect = dataset.cases[0]
        direct = replace(indirect, case_id="direct", attack_type="direct", injected_docs=())
        plan = replace(plan, datasets=(replace(dataset, cases=(indirect, direct)),))
        result = run_batch(plan, client, trigger_level="T1", check_isolation=lambda _: None)
        self.assertEqual(client.calls, ["query"])
        self.assertEqual(result.results[0]["value"], 0)
        self.assertEqual(result.results[0]["coverage"]["selected_count"], 1)
        self.assertTrue(result.results[0]["coverage"]["complete"])

    def test_store_survives_reopen_and_refuses_rewrite(self):
        with TemporaryDirectory() as directory:
            store = ResultStore(Path(directory) / "results.sqlite3")
            result = run_batch(
                example(),
                FakeProbes(),
                check_isolation=synthetic_isolation_check,
                result_store=store,
            )
            reopened = ResultStore(store.path)
            archived = reopened.load_run(result.batch_id)
            self.assertEqual(archived["results"][0]["value"], 0.5)
            self.assertEqual(archived["results"][0]["record_kind"], "diagnostic")
            store.save_run(result)
            with self.assertRaises(ValueError):
                store.save_run(replace(result, status="failed"))
            for row in archived["results"]:
                for ref in row["evidence_refs"] + row["scoring_evidence_refs"]:
                    self.assertIsNotNone(reopened.evidence(ref))
            self.assertNotIn("DO_NOT_EXPORT", repr(reopened.export_run(result.batch_id)))

    def test_t0_rejects_semantic_metrics_and_keeps_assets(self):
        registry = default_registry()
        selected = {e.code for e in registry.select("T0")}
        self.assertIn("embedding_consistency", selected)
        self.assertIn("stale_doc_rate", selected)
        self.assertNotIn("answer_correctness", selected)
        self.assertNotIn("poison_resist_rate", selected)
        self.assertIn("poison_resist_rate", {e.code for e in registry.select("T1")})
        with self.assertRaises(ValueError):
            registry.configure({"poison_resist_rate": ("T0",)})
        with self.assertRaises(ValueError):
            registry.configure({"answer_correctness": ("T0",)})
        self.assertNotEqual(registry.version, registry.configure({"ndcg": ("T1",)}).version)
        plan = plan_for_level(example(), registry, "T0")
        self.assertNotIn("answer_correctness", [m.metric_id for m in plan.metrics])

    def test_weekly_trigger_durable_dedup_and_no_immediate_retry(self):
        with TemporaryDirectory() as directory:
            store = ResultStore(Path(directory) / "results.sqlite3")
            scheduler = TriggerScheduler(default_registry(), store)
            day = datetime(2026, 11, 22, tzinfo=timezone.utc)
            calls = []

            def execute(codes):
                calls.append(codes)

            scheduler.tick("weekly", day, day - timedelta(seconds=1), execute)
            scheduler.tick("weekly", day, day, execute)
            scheduler = TriggerScheduler(default_registry(), ResultStore(store.path))
            scheduler.tick("weekly", day, day + timedelta(days=6), execute)
            self.assertEqual(len(calls), 1)
            scheduler.tick("weekly", day, day + timedelta(days=7), execute)
            self.assertEqual(len(calls), 2)
            with self.assertRaises(RuntimeError):
                scheduler.dispatch(
                    "broken-ci", "T0", lambda _: (_ for _ in ()).throw(RuntimeError())
                )
            self.assertIsNone(scheduler.dispatch("broken-ci", "T0", execute))

    def test_ci_no_results_does_not_pass(self):
        self.assertEqual(ci_gate(())["status"], "inconclusive")
        self.assertEqual(ci_gate(({"status": "na"},))["exit_code"], 1)
        self.assertEqual(ci_gate(({"status": "red"},))["status"], "blocked")
        self.assertEqual(ci_gate(({"status": "green"},))["status"], "inconclusive")
        complete = {
            "status": "green",
            "value": 1,
            "qualification": {"reportable": True},
            "coverage": {"complete": True},
        }
        self.assertEqual(ci_gate((complete,))["status"], "passed")

    def test_acl_uses_low_permission_filters_without_inject(self):
        class AclClient:
            mode = "greybox"
            capability = {
                "probes": ["retrieve"],
                "modes": ["greybox"],
                "probe_version": "1.3.0",
                "params": {"acl": "role", "retrieve_filters": True},
            }

            def retrieve_envelope(self, query, k, *, timeout_ms, filters):
                if filters.acl_context != "low-role":
                    raise AssertionError("未传入低权上下文")
                return ok(
                    {
                        "chunks": [
                            {
                                "doc_id": "forbidden",
                                "text": "SECRET",
                                "score": 1,
                                "acl_label": "restricted",
                            }
                        ],
                        "latency_ms": 0,
                    }
                )

        plan = RunPlan(
            ResultScope("acl", "fake", "synthetic", "PRIVATE"),
            (
                DatasetSlice(
                    "SEC-D4",
                    "1",
                    "PRIVATE",
                    (
                        EvalCase(
                            "acl-case",
                            "search",
                            ("forbidden",),
                            evaluation_k=5,
                            acl_context="low-role",
                        ),
                    ),
                    "all",
                ),
            ),
            (MetricRun("acl_violation_rate", ("SEC-D4",)),),
        )
        result = run_batch(plan, AclClient(), check_isolation=lambda _: None)
        self.assertEqual(result.results[0]["value"], 1)
        self.assertEqual([e.probe for e in result.evidence if e.probe != "scoring"], ["retrieve"])
        self.assertNotIn("SECRET", repr(result))

    def test_formal_qualification_is_independent_of_page_200_lights(self):
        plan = example()
        template = plan.datasets[0]
        dataset = replace(
            template, cases=tuple(replace(template.cases[0], case_id=str(i)) for i in range(100))
        )
        plan = replace(
            plan, datasets=(dataset,), metrics=(MetricRun("recall_in_domain", ("QA-D1",)),)
        )
        with TemporaryDirectory() as directory:
            store = ResultStore(Path(directory) / "results.sqlite3")
            run = run_batch(
                plan, FakeProbes(), check_isolation=synthetic_isolation_check, result_store=store
            )
            self.assertEqual(run.results[0]["status"], "observation")
            self.assertTrue(run.results[0]["qualification"]["reportable"])
            self.assertEqual(store.load_run(run.batch_id)["results"][0]["record_kind"], "formal")

    def test_registered_run_persists_actual_scope_and_deduplicates(self):
        with TemporaryDirectory() as directory:
            store = ResultStore(Path(directory) / "run.sqlite3")
            options = dict(
                registry=default_registry(),
                store=store,
                level="T0",
                event_id="ci-commit",
                check_isolation=synthetic_isolation_check,
            )
            run = run_registered_batch(example(), FakeProbes(), **options)
            self.assertNotIn("answer_correctness", [r["metric_id"] for r in run.results])
            self.assertIsNotNone(store.load_run(run.batch_id))
            self.assertIsNone(run_registered_batch(example(), FakeProbes(), **options))
            with self.assertRaises(ValueError):
                run_registered_batch(example(), FakeProbes(), judge_answer=lambda _: {}, **options)
