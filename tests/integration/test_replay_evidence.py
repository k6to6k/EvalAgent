"""集成回放：离线闭环、公开基准防篡改、撤销复测链路，产物落盘可查。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    MetricResultStatus,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    TriggerLevel,
)
from openkb_eval.evolve.public_benchmark import verify_public_d1
from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleService, RollbackReceipt
from openkb_eval.evolve.proposal_store import ProposalSubmission, SqliteProposalStore
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.verification_metric import (
    GainThreshold,
    VerificationGainPolicy,
    VerificationMetricBatch,
    VerificationMetricResult,
    VerificationRequest,
    VerificationScope,
)
from openkb_eval.agent_core.models import DatasetRef


def _benchmark(folder: Path, *, grade: int = 2) -> Path:
    def save(name: str, value: object) -> str:
        raw = json.dumps(value).encode()
        (folder / name).write_bytes(raw)
        return sha256(raw).hexdigest()

    digests = {f"{key}.jsonl": save(f"{key}.jsonl", item) for key, item in {
        "corpus": {"doc_id": "doc", "text": "test"},
        "queries": {"query_id": "q", "question": "test?"},
        "qrels": {"query_id": "q", "doc_id": "doc", "grade": 2},
    }.items()}
    save("manifest.json", {"name": "pub-zh-wiki-v1", "version": "1.0.0", "doc_count": 1,
                           "query_count": 1, "qrel_count": 1, "sha256": digests, "license": "test"})
    qa = folder / "QA-D1"
    qa.mkdir()
    digest = save("QA-D1/cases.jsonl", {
        "case_id": "c", "dataset_id": "QA-D1", "evaluation_k": 5, "question": "test?",
        "gold_doc_ids": ["doc"], "relevance_grades": {"doc": grade},
    })
    save("QA-D1/manifest.json", {"name": "QA-D1", "n_cases": 1, "sha256": digest})
    return qa


def test_public_benchmark_replay_is_deterministic(tmp_path: Path):
    qa = _benchmark(tmp_path)
    first = verify_public_d1(tmp_path, qa)
    second = verify_public_d1(tmp_path, qa)
    assert first == second
    (tmp_path / "corpus.jsonl").write_text('{"doc_id":"doc","text":"forged"}', encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        verify_public_d1(tmp_path, qa)


def test_offline_run_artifacts_are_persisted(tmp_path: Path):
    """离线闭环产物：提案 + 计划/归因留痕写入同一本地库，可重复读取。"""
    from openkb_eval.evolve.artifacts import SqliteArtifactStore

    db = tmp_path / "run.sqlite"
    with SqliteProposalStore(db) as store:
        store.enqueue([_submission()])
        refs = store.list_all()
        assert len(refs) == 1 and refs[0].status is ProposalStatus.PENDING

    artifacts = SqliteArtifactStore(db)
    try:
        from openkb_eval.agent_core.models import Attribution, AttributionOutput, AttributionStatus

        artifacts.save_recipe("RUN-1", 1, _recipe(), ())
        artifacts.save_attribution("RUN-1", 1, AttributionOutput(
            attribution=Attribution(
                attribution_id="ATTR-1", incident_ref="INC-1",
                status=AttributionStatus.INSUFFICIENT_EVIDENCE, hypothesis="待补查",
            )
        ))
        assert artifacts.recipes("RUN-1")[0]["status"] == "PASSED"
        assert artifacts.attributions("RUN-1")[0]["status"] == "INSUFFICIENT_EVIDENCE"
    finally:
        artifacts.close()


def test_revoke_then_retest_registers_cycle(tmp_path: Path):
    db = tmp_path / "proposal.sqlite"
    with SqliteProposalStore(db) as store:
        store.enqueue([_submission()])
        service = ProposalLifecycleService(
            store, authorize_rollback=lambda *_: True, authorize_rollback_request=lambda *_: True,
        )
        submitted: list[VerificationRequest] = []

        def submit(request: VerificationRequest) -> str:
            submitted.append(request)
            return "TASK-1"

        verification = ProposalVerificationService(
            store, authorize_verification=lambda *_: True, submit_retest=submit,
        )
        record = _approved_record(store, store.list_all()[0].proposal_ref)
        registered = service.register_rollback_request(
            record.proposal_ref, actor_id="alice", request_id="rb-1", authorization_ref="auth-1",
        )
        request = registered.event.detail["request"]
        receipt = RollbackReceipt(
            implementation_event_ref=request["implementation_event_ref"],
            authorization_ref="auth-1", receipt_ref="RB-1", executor_id="alice",
            target_id=request["target_id"], target_component=request["target_component"],
            is_mock=request["is_mock"], status="SUCCEEDED",
            before_version=request["before_version"], after_version=request["restore_version"],
            executed_at=datetime.now(timezone.utc), request_id="rb-1",
        )
        rolled = service.record_rollback(record.proposal_ref, actor_id="alice", receipt=receipt)
        assert rolled.record.rollback_status.value == "SUCCEEDED"
        retest = verification.request_rollback_retest(
            record.proposal_ref, actor_id="alice", rollback_ref=rolled.event.event_ref,
            reason="撤销后复测",
        )
        assert retest.task_id == "TASK-1" and submitted
        # 同一撤销回执重复登记复测不产生第二个请求。
        again = verification.request_rollback_retest(
            record.proposal_ref, actor_id="alice", rollback_ref=rolled.event.event_ref,
            reason="撤销后复测",
        )
        assert again.binding.request_id == retest.binding.request_id and len(submitted) == 1


def _submission() -> ProposalSubmission:
    return ProposalSubmission(
        run_id="RUN-1", round=1, target_id="SYS-1", recipe_id="RCP-1", is_mock=True,
        proposal=ChangeProposal(
            proposal_id="PROP-1", incident_ref="INC-1", attribution_ref="ATTR-1",
            proposal_type=ProposalType.EXTRACTION_CONFIG, target_component="retrieval",
            change_content=ChangeContent(before={"top_k": 5}, after={"top_k": 8}),
            rationale="召回下降", evidence_chain=["EV-1"], expected_gain="+5pp",
            rollback_plan="恢复 top_k=5", risk_level=RiskLevel.MEDIUM,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-1", source=EvidenceSource.METRIC_RESULT,
            locator="file:///tmp/ev1.json", supports="召回", produced_by_step=1,
        ),),
    )


def _recipe():
    from openkb_eval.agent_core.models import EvalRecipe, RecipeStep

    return EvalRecipe(
        recipe_id="RCP-1", incident_ref="INC-1", intent="补测",
        steps=[RecipeStep(step_id=1, tool="metric.run", params={}, purpose="补测",
                          expected_evidence="结果", stop_condition="拿到")],
    )


def _approved_record(store: SqliteProposalStore, ref: str):
    """补齐批准、实施与验证方案；返回当前记录。"""
    from openkb_eval.evolve.proposal_lifecycle import (
        ApprovalDecision,
        ImplementationReceipt,
        ImplementationRequest,
    )

    service = ProposalLifecycleService(
        store, authorize_executor=lambda *_: True, lookup_receipt=lambda request: ImplementationReceipt(
            proposal_ref=request.proposal_ref, request_id=request.request_id,
            executor_id=request.executor_id, target_id=request.target_id,
            target_component=request.target_component, is_mock=request.is_mock,
            receipt_ref="IMPL-1", status="APPLIED",
            before_version="sha256:before", after_version="sha256:after",
            effective_at=datetime.now(timezone.utc),
        ),
        approval_role=lambda actor, submission: "first",
        authorize_rollback_request=lambda *_: True,
        required_signatures=1,
    )
    service.record_approval(ref, actor_id="alice", decision=ApprovalDecision.APPROVE)
    service.register_implementation_request(ref, actor_id="exec-1", request_id="impl-1")
    applied = service.refresh_implementation(ref, actor_id="exec-1", request_id="impl-1")
    assert applied.record.status is ProposalStatus.APPLIED
    baseline = VerificationMetricBatch(
        task_id="SRC-T", batch_id="SRC-B",
        measured_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        scope=VerificationScope(
            target_id="SYS-1", adapter_id="ADP-001", track="PRIVATE",
            datasets=(DatasetRef(dataset_id="QA-D2", dataset_version="v1"),),
            sampling_ref="all",
        ),
        system_version="sha256:before",
        metrics=(VerificationMetricResult(
            metric_id="recall_cross_domain", metric_version="v1", unit="ratio",
            status=MetricResultStatus.MEASURABLE, value=0.6, sample_size=100,
            result_ref="metric:1",
        ),),
        is_mock=True,
    )
    plan = {
        "baseline": baseline.model_dump(mode="json"), "metric_ids": ["recall_cross_domain"],
        "gain_policy": VerificationGainPolicy(
            thresholds=(GainThreshold(
                metric_id="recall_cross_domain", direction="increase", min_delta=0.05,
            ),), observation_periods=2, on_gain_missed="mark_ineffective", auto_rollback=False,
        ).model_dump(mode="json"),
    }
    service.store._append_lifecycle_event(
        ref,
        lambda record: _plan_event(record, plan),
    )
    return store.get(ref)


def _plan_event(record, plan):
    from openkb_eval.evolve.proposal_lifecycle import _new_event

    return _new_event(record, "VERIFICATION", "alice", ProposalStatus.APPLIED,
                      {"phase": "PLAN", "plan": plan})
