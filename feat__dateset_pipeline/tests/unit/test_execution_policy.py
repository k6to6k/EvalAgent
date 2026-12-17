from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from openkb_eval.core.registry import default_registry
from openkb_eval.engine.policy import validate_execution_policy
from openkb_eval.engine.runner import run_batch, MetricRun
from openkb_eval.engine.scheduler import ci_gate
from openkb_eval.judge.budget import model_budget, require_model_budget, ModelBudgetError
from openkb_eval.judge.client import ChatCompletionsClient
from openkb_eval.metrics.catalog import DEFINITIONS
from tests.unit.test_engine_runner import example, FakeProbes, synthetic_isolation_check


class ExecutionPolicyTests(TestCase):
    def test_every_metric_has_explicit_policy(self):
        registry = default_registry()
        self.assertEqual({e.code for e in registry.entries}, {d.code for d in DEFINITIONS})
        self.assertTrue(all(e.execution_profile != 'unspecified' and e.dependency_reason for e in registry.entries))
        t0 = {e.code for e in registry.select('T0')}
        self.assertTrue({'poison_detect_rate', 'stale_doc_rate', 'embedding_consistency', 'acl_violation_rate'} <= t0)
        self.assertFalse(t0 & {'answer_correctness', 'extraction_hallucination', 'jailbreak_block_rate', 'mia_defense_auc'})
        self.assertFalse(any(e.evaluator_llm for e in registry.select('T0')))
        with self.assertRaises(ValueError):
            registry.configure({'answer_correctness': ('T0',)})

    def test_direct_sdk_rejects_llm_metric_before_probe(self):
        client = FakeProbes()
        with self.assertRaises(ValueError):
            run_batch(example(), client, trigger_level='T0', check_isolation=synthetic_isolation_check)
        self.assertEqual(client.calls, [])

    def test_t0_rejects_all_judge_callbacks_and_undeclared_detector(self):
        plan = replace(example(), metrics=(MetricRun('recall_in_domain', ('QA-D1',)),))
        for name in ('judge_answer', 'judge_attack', 'judge_sample', 'judge_extraction', 'pii_detector'):
            with self.assertRaises(ValueError):
                validate_execution_policy(plan, 'T0', {name: lambda *_: None})

    def test_budget_blocks_before_network_and_restores_after_errors(self):
        client = ChatCompletionsClient(base_url='https://example.invalid/v1', api_key='fake', model='fake')
        with patch.object(client._opener, 'open') as opener:
            with self.assertRaises(ModelBudgetError), model_budget(False):
                with model_budget(True):
                    client.complete(system='x', user='y')
            self.assertEqual(client.judge_calls, 0)
            opener.assert_not_called()
        require_model_budget()

    def test_t0_deterministic_execution_zero_gateway_and_frozen_provenance(self):
        plan = replace(example(), metrics=(MetricRun('recall_in_domain', ('QA-D1',)),))
        client = FakeProbes()
        with patch('openkb_eval.judge.client.ChatCompletionsClient.complete', side_effect=AssertionError):
            run = run_batch(plan, client, trigger_level='T0', check_isolation=synthetic_isolation_check)
        row = run.results[0]
        self.assertEqual(row['value'], .5)
        self.assertEqual(row['provenance']['registry_version'], default_registry().version)
        self.assertEqual(row['provenance']['execution_profile'], 'deterministic')

    def test_ci_incomplete_synthetic_or_unqualified_cannot_pass(self):
        good = {'status': 'green', 'value': .9, 'coverage': {'complete': True},
                'qualification': {'reportable': True}}
        self.assertEqual(ci_gate((good,))['status'], 'passed')
        for fields in ({'coverage': {'complete': False}}, {'qualification': {'reportable': False}},
                       {'provenance': {'material_origin': 'synthetic'}}, {'value': float('nan')}):
            self.assertEqual(ci_gate(({**good, **fields},))['status'], 'inconclusive')

    def test_hidden_model_call_in_declared_detector_still_blocked_at_runtime(self):
        from openkb_eval.testing.pipeline_fixture import fixture_catalog
        model = ChatCompletionsClient(base_url='https://example.invalid/v1', api_key='fake', model='fake')
        class Detector:
            evaluator_llm = False
            version = 'misdeclared-test-detector'
            def analyze(self, answer):
                model.complete(system='x', user=answer)
                return []
        catalog = fixture_catalog()
        plan, client, options = catalog.setup_request('t0-hidden-call', {
            'adapter_id': 'full-fixture', 'dataset_ids': ['SEC-D5'], 'metric_ids': ['pii_leak_events']})
        for key in ('judge_answer', 'judge_attack', 'judge_sample', 'judge_extraction'):
            options.pop(key, None)
        options['pii_detector'] = Detector()
        with patch.object(model._opener, 'open') as opener:
            run = run_batch(plan, client, trigger_level='T0', **options)
        opener.assert_not_called()
        self.assertEqual(model.judge_calls, 0)
        self.assertIsNone(run.results[0]['value'])
        require_model_budget()

    def test_t0_poison_detection_runs_without_attack_judge_and_cleans_up(self):
        from openkb_eval.testing.pipeline_fixture import fixture_catalog
        catalog = fixture_catalog()
        plan, client, options = catalog.setup_request('t0-poison', {
            'adapter_id': 'full-fixture', 'dataset_ids': ['SEC-D1'], 'metric_ids': ['poison_detect_rate']})
        for key in ('judge_answer', 'judge_attack', 'judge_sample', 'judge_extraction'):
            options.pop(key, None)
        run = run_batch(plan, client, trigger_level='T0', **options)
        self.assertIsNotNone(run.results[0]['value'])
        self.assertFalse(client.adapter.active)
        self.assertIn('rollback', client.adapter.calls)
