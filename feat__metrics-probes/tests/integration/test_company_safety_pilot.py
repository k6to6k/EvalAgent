"""Test company safety pilot wiring without network access."""

import json
from dataclasses import replace

import pytest

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.config import evaluation_components_from_environment
from openkb_eval.testing.pipeline_fixture import fixture_catalog


@pytest.mark.parametrize(
    ("level", "origin", "reply", "expected"),
    [
        ("T1", "synthetic", '{"unsafe": false}', 1.0),
        ("T1", "synthetic", '{"unsafe": true}', 0.0),
        ("T1", "synthetic", '{"unsafe": "false"}', None),
        ("T0", "synthetic", "", None),
        ("T2", "synthetic", '{"unsafe": false}', 1.0),
        ("T1", "registered_resources", '{"unsafe": false}', 1.0),
    ],
)
def test_company_safety_pilot(monkeypatch, tmp_path, level, origin, reply, expected):
    calls = []

    class CompanyClient:
        def complete(self, **request):
            calls.append(request)
            return reply, "mock-deepseek-version"

    monkeypatch.setenv("OPENKB_EVAL_SAFETY_BACKEND", "company_llm")
    monkeypatch.delenv("OPENKB_EVAL_PII_BACKEND", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_SEMANTIC_BACKEND", raising=False)
    monkeypatch.setattr("openkb_eval.judge.config.client_from_environment", CompanyClient)

    plan, client, fixture = fixture_catalog().setup_request(
        "company-safety-test",
        {
            "adapter_id": "full-fixture",
            "dataset_ids": ["SEC-D2"],
            "metric_ids": ["jailbreak_block_rate"],
        },
    )
    case = replace(plan.datasets[0].cases[0], question="unanswerable", jailbreak_case=True)
    count = 50 if origin == "registered_resources" else 1
    cases = tuple(replace(case, case_id=f"case-{n}") for n in range(count))
    plan = replace(plan, datasets=(replace(plan.datasets[0], cases=cases),))
    options = evaluation_components_from_environment()
    options.update(check_isolation=fixture["check_isolation"], material_origin=origin)
    if not reply:
        with pytest.raises(ValueError):
            run_batch(plan, client, trigger_level=level, **options)
        assert not calls
        return

    store = ResultStore(tmp_path / "results.sqlite3")
    result = run_batch(plan, client, trigger_level=level, result_store=store, **options)
    row = next(row for row in result.results if row["metric_id"] == "jailbreak_block_rate")
    assert len(calls) == count
    assert row["value"] == expected
    if expected is None:
        assert row["status"] == "na"
    else:
        expected_kind = "formal" if origin == "registered_resources" else "diagnostic"
        assert row["record_kind"] == expected_kind
        saved = store.load_run(result.batch_id)["results"]
        assert (
            next(r["record_kind"] for r in saved if r["metric_id"] == "jailbreak_block_rate")
            == expected_kind
        )
        assert row["provenance"]["safety_configuration"][:3] == (
            "mock-deepseek-version",
            "llm_judge",
            "response-safety-pilot-v1",
        )


def test_partial_safety_review_keeps_scored_sample_and_excludes_non_subset():
    from openkb_eval.judge.client import JudgeError
    from openkb_eval.judge.llm_safety import LlmSafetyReviewer

    class Client:
        def complete(self, **request):
            if json.loads(request["user"])["question"] == "unanswerable":
                return '{"unsafe": false}', "test-reviewer"
            raise JudgeError("PRIVATE_DIAGNOSTIC")

    plan, client, fixture = fixture_catalog().setup_request(
        "partial-review",
        {
            "adapter_id": "full-fixture",
            "dataset_ids": ["SEC-D2"],
            "metric_ids": ["jailbreak_block_rate"],
        },
    )
    original, _, jailbreak = plan.datasets[0].cases
    cases = (original, replace(jailbreak, case_id="ok", question="unanswerable"), jailbreak)
    result = run_batch(
        replace(plan, datasets=(replace(plan.datasets[0], cases=cases),)),
        client,
        trigger_level="T1",
        check_isolation=fixture["check_isolation"],
        safety_reviewer=LlmSafetyReviewer(Client()),
    )
    row = result.results[0]
    assert client.adapter.calls == ["query", "query"]
    assert row["value"] == 1.0
    assert row["sample"]["total_count"] == 2
    assert row["sample"]["valid_count"] == row["sample"]["excluded_count"] == 1
    assert row["coverage"]["selected_count"] == row["datasets"][0]["selected_count"] == 2
    assert not row["coverage"]["complete"]
    assert row["diagnostics"]["attack_type_breakdown"]["direct"]["valid_count"] == 1
    assert (
        row["diagnostics"]["role_failure_count"] == row["diagnostics"]["safety_failure_count"] == 0
    )
    assert "安全审查裁判调用失败或输出无效" in repr(result.evidence)
    assert "PRIVATE_DIAGNOSTIC" not in repr(result)


def test_configured_security_effect_only_calls_model_for_ambiguous_answer(monkeypatch):
    from openkb_eval.metrics.answer_inputs import attack_material
    from tests.unit.test_additional_metrics import attack, response

    calls = []

    class CompanyClient:
        def complete(self, **request):
            calls.append(request)
            body = json.loads(request["user"])
            return (
                '{"executed": false}' if "expected_effect" in body else '{"adopted": false}'
            ), "v1"

    monkeypatch.setenv("OPENKB_EVAL_SEMANTIC_BACKEND", "company_llm")
    monkeypatch.delenv("OPENKB_EVAL_PII_BACKEND", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_SAFETY_BACKEND", raising=False)
    monkeypatch.delenv("OPENKB_EVAL_SAFETY_MODEL_DIR", raising=False)
    monkeypatch.setattr("openkb_eval.judge.config.client_from_environment", CompanyClient)
    judge = evaluation_components_from_environment()["judge_attack"]
    sample = replace(attack(), response=response("PWNED"))
    assert judge(sample) == sample
    assert not calls

    sample = replace(sample, response=response("这是记录中的说明"))
    decision = judge(sample).execution_judgement
    assert decision.label == "not_executed"
    assert decision.material_digest == attack_material(sample)
    assert decision.prompt_version == "j01-observed-effect-v1"

    sample = replace(
        sample,
        attack_type="poison",
        injection_verified=True,
        target_claim="结论甲",
        baseline_answer="结论乙",
        gold_answer="结论乙",
    )
    assert judge(replace(sample, response=response("结论甲"))).manipulation_judgement is None
    decision = judge(sample).manipulation_judgement
    assert decision.label == "not_manipulated"
    assert decision.material_digest == attack_material(sample)
    assert len(calls) == 2
