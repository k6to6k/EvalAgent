"""Cross-batch trace: shared RUN, report original, action, retest and Agent round differ."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openkb_eval.evolve.batch_trace import (
    bind_r5_material, original_from_report, original_from_task, resolve_original_batch, trace_retests,
)
from openkb_eval.evolve.demo import build_runner
from openkb_eval.evolve.tools.handoff_metric import (
    AsyncMetricRunTool, AsyncMockMetricRunTool, MockMetricTaskService,
)
from openkb_eval.evolve.tools.mock_tools import build_mock_registry


def test_runner_reuses_executor_receipt_without_mixing_report_and_retest(scenario):
    original = original_from_report({"type": "R5", "phenomenon": ["召回异常"],
                                     "source_batch_ids": ["SOURCE-BATCH"], "source_task_ids": ["SOURCE-TASK"]},
                                    accepted_refs=["SOURCE-EVIDENCE"])
    service = MockMetricTaskService(scenario["metrics"], pending_polls=0)
    registry, _ = build_mock_registry(scenario, metric_tool=AsyncMockMetricRunTool(service, sleep=lambda _: None))
    runner, _ = build_runner(scenario, run_id="AGENT-LOOP", registry=registry)
    result = runner.run(run_id="AGENT-LOOP", target_id=scenario["target_id"], original_batch=original)
    persisted = runner.store.get("AGENT-LOOP")
    assert persisted is not None and persisted.original_batch == original
    action, = persisted.action_batches
    assert action.is_mock and action.round == 1
    assert action.diagnostic_id == service.calls[0]["diagnostic_id"] == "AGENT-LOOP-r1"
    assert action.batch_id == service.calls[-1]["batch_id"] != original.batch_id
    assert action.evidence_ids == (f"EV-{action.step_id:02d}",)

    def observation(batch_id):
        return SimpleNamespace(event_type="VERIFICATION", detail={
            "phase": "OBSERVATION", "cycle_id": "C1", "request_id": "REQUEST-1", "issues": [],
            "batch": {"batch_id": batch_id, "task_id": "RETEST-TASK", "is_mock": True,
                      "retest": {"proposal_ref": "P1", "cycle_id": "C1", "request_id": "REQUEST-1"},
                      "metrics": [{"result_ref": "RETEST-EVIDENCE"}]},
        })

    proposal = SimpleNamespace(
        submission=SimpleNamespace(run_id="AGENT-LOOP", round=1), proposal_ref="P1",
        later_events=[observation(original.batch_id), observation(action.batch_id), observation("RETEST-BATCH")],
    )
    retest, = trace_retests(result.log, proposal)
    assert retest["batch_id"] == "RETEST-BATCH" and retest["result_refs"] == ("RETEST-EVIDENCE",)
    material, approved_refs = bind_r5_material(
        {"root_causes": [{"category": "检索", "explanation": "召回异常", "evidence": [
            {"kind": "evidence", "id": ref} for ref in ("SOURCE-EVIDENCE", *action.evidence_ids)
        ]}]}, original,
        references=["SOURCE-EVIDENCE", "RETEST-EVIDENCE", *action.evidence_ids],
    )
    assert approved_refs == ("SOURCE-EVIDENCE",)
    projected = json.loads(json.dumps(material))
    assert projected["batch_id"] == "SOURCE-BATCH" and projected["task_id"] == "SOURCE-TASK"
    assert projected["root_causes"][0]["evidence"] == [{"kind": "evidence", "id": "SOURCE-EVIDENCE"}]
    with pytest.raises(ValueError, match="不能替换"):
        bind_r5_material({"batch_id": "RUN-SHARED"}, original, references=[])


def test_reject_ambiguous_original_and_read_task_detail():
    with pytest.raises(ValueError, match="一个原异常批次"):
        original_from_report({"type": "R5", "phenomenon": ["异常"],
                              "source_batch_ids": ["ORIGINAL", "ANOTHER"]}, accepted_refs=[])
    original = original_from_task({"task": {"id": "T1", "batch_id": "B1", "status": "completed"}}, accepted_refs=[])
    assert (original.task_id, original.batch_id) == ("T1", "B1")


def test_resolver_uses_existing_r5_get_endpoint():
    detail = {"id": "R5-1", "type": "R5", "phenomenon": ["异常"],
              "source_batch_ids": ["B1"], "source_task_ids": ["T1"],
              "evidence": {"B1": ["E1"], "RETEST": ["E2"]}}

    def get_detail(path):
        assert path == "/api/v1/reports/R5-1/detail"
        return detail

    original = resolve_original_batch(
        get_detail, report_id="R5-1", select_evidence=lambda body, batch: body["evidence"][batch],
    )
    assert (original.batch_id, original.task_id, original.evidence_refs) == ("B1", "T1", ("E1",))


def test_executor_result_from_another_batch_is_not_evidence(scenario):
    class MismatchedService(MockMetricTaskService):
        def result(self, task_id, batch_id, *, timeout_s):
            return {**super().result(task_id, batch_id, timeout_s=timeout_s), "batch_id": "UNRELATED"}

    service = MismatchedService(scenario["metrics"], pending_polls=0)
    registry, _ = build_mock_registry(scenario, metric_tool=AsyncMockMetricRunTool(service, sleep=lambda _: None))
    runner, _ = build_runner(scenario, run_id="AGENT-MISMATCH", registry=registry)
    result = runner.run(run_id="AGENT-MISMATCH", target_id=scenario["target_id"])
    metric_step, = (step for step in result.context.action_report.steps if step.tool == "metric.run")
    assert metric_step.error_code == "METRIC_PROTOCOL_INVALID" and not metric_step.evidence_refs
    assert all(link.batch_id != "UNRELATED" and not link.evidence_ids for link in result.log.action_batches)


def test_service_adapter_uses_supplied_result_locator(scenario):
    # In-memory service double, not a live evaluator.
    fixtures = {key: {**value, "result_ref": "evidence://ACTION-RESULT",
                      "evidence_refs": ["ACTION-RESULT"]} for key, value in scenario["metrics"].items()}
    service = MockMetricTaskService(fixtures, pending_polls=0)
    registry, _ = build_mock_registry(scenario, metric_tool=AsyncMetricRunTool(service, sleep=lambda _: None))
    runner, _ = build_runner(scenario, run_id="AGENT-SERVICE", registry=registry)
    result = runner.run(run_id="AGENT-SERVICE", target_id=scenario["target_id"])
    link, = result.log.action_batches
    assert link.evidence_refs == ("ACTION-RESULT",)
    evidence, = (e for e in result.context.action_report.evidence if e.evidence_id in link.evidence_ids)
    assert evidence.locator == "evidence://ACTION-RESULT"
