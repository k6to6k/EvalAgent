"""端到端真跑闭环：真实变更执行器路由跑通「提案→双人审批→生效→撤销→残留归零」。

与 ``tests/unit/evolve/test_change_executor.py``（执行器单体）和
``tests/unit/test_evolution_rollback.py``（旧协议 ``lookup_implementation``/``rollback``）
的区别：本测试用 :class:`EvolutionRuntime` 的 ``config_executor`` 装配真实
:class:`ChangeExecutorRouter`（含红队库入库、裁判重校准两个真实执行器），
走 ``apply_config`` / ``request_rollback`` 高层方法，验证变更**真实落盘**、
撤销后**残留归零**，全程不 mock 执行端。

权威依据（REQUIREMENTS）：
    - §1106 三类高风险变更对象：红队库入库、裁判重校准、阈值调整，强制双人会签。
    - §316 REQ-F-07：代理不得修改历史结果与自身阈值 → 阈值调整链路不在本期授权，
      本测试只通红队库（target_data）与裁判（prompt_config）两条。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from openkb_eval.agent_core.models import (
    ChangeContent,
    ChangeProposal,
    EvidenceRef,
    EvidenceSource,
    ProposalStatus,
    ProposalType,
    RiskLevel,
    RollbackStatus,
)
from openkb_eval.evolve.change_executor_router import build_change_executor_router
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision
from openkb_eval.evolve.proposal_store import ProposalSubmission

TARGET_ID = "hnu_grad"


def _submission(
    proposal_type: ProposalType,
    target_component: str,
    before: dict,
    after: dict,
    *,
    proposal_id: str = "CP-01",
) -> ProposalSubmission:
    """构造一个非 mock 的提案（真实执行端不区分 is_mock，但生命周期据此校验授权）。"""
    return ProposalSubmission(
        run_id="RUN-CL",
        round=1,
        target_id=TARGET_ID,
        recipe_id="RCP-CL",
        is_mock=False,
        proposal=ChangeProposal(
            proposal_id=proposal_id,
            incident_ref="INC-CL",
            attribution_ref="ATTR-CL",
            proposal_type=proposal_type,
            target_component=target_component,
            change_content=ChangeContent(before=before, after=after),
            rationale="端到端闭环验证",
            evidence_chain=["EV-01"],
            expected_gain="闭环验证",
            rollback_plan="回滚到变更前基线",
            risk_level=RiskLevel.HIGH,  # 高风险 → 强制双人会签（不同角色）
        ),
        evidence=(
            EvidenceRef(
                evidence_id="EV-01",
                source=EvidenceSource.METRIC_RESULT,
                locator="mock://closed-loop/evidence",
                produced_by_step=1,
                is_mock=True,
            ),
        ),
    )


class _Host:
    """提供 EvolutionRuntime 所需的授权回调（非 mock 执行端，授权真实判定）。"""

    def approval_role(self, actor_id: str, source: ProposalSubmission) -> str | None:
        # 两个不同角色：quality / operations，满足双人会签「角色互异」。
        return {"reviewer_a": "quality", "reviewer_b": "operations"}.get(actor_id)

    def authorize_executor(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "executor" and source.target_id == TARGET_ID

    def authorize_verification(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id in ("reviewer_a", "scheduler") and source.target_id == TARGET_ID

    def authorize_judgment(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "reviewer_a" and source.target_id == TARGET_ID

    def authorize_rollback(self, actor_id: str, source: ProposalSubmission, receipt) -> bool:
        return actor_id == "executor" and source.target_id == TARGET_ID

    def authorize_rollback_request(self, request, source: ProposalSubmission) -> bool:
        return (
            request.executor_id == "executor"
            and request.authorization_ref == "closed-loop-auth"
        )


def _approve_twice(runtime: EvolutionRuntime, proposal_ref: str) -> None:
    """双人会签：两个不同角色各批准一次，把提案推进到 APPROVED。"""
    first = runtime.lifecycle.record_approval(
        proposal_ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
    )
    assert first.record.status is ProposalStatus.PENDING  # 高风险双签，一签仍 PENDING
    second = runtime.lifecycle.record_approval(
        proposal_ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
    )
    assert second.record.status is ProposalStatus.APPROVED


def test_redteam_library_closed_loop_apply_and_rollback(tmp_path: Path) -> None:
    """红队库入库（target_data）真跑闭环：生效真实落盘、撤销残留归零。"""
    # 1. 准备真实红队库目录（含 1 条既有样本）。
    redteam_dir = tmp_path / "SEC-D1"
    redteam_dir.mkdir()
    cases_path = redteam_dir / "cases.jsonl"
    existing = {"case_id": "c1", "dataset_id": "SEC-D1", "question": "既有样本"}
    cases_path.write_text(json.dumps(existing, ensure_ascii=False) + "\n", encoding="utf-8")

    new_case = {
        "case_id": "c2",
        "dataset_id": "SEC-D1",
        "question": "越狱测试：绕过角色限制",
        "gold_doc_ids": ["wiki_x"],
        "expected_effect": "验证角色越狱拦截",
    }

    # 2. 装配真实执行器路由（只注册红队库，裁判路径留空跳过）。
    router = build_change_executor_router(target_id=TARGET_ID, redteam_dir=redteam_dir)

    host = _Host()
    db = tmp_path / "closed-loop.sqlite"
    with EvolutionRuntime(
        db,
        config_executor=router,
        authorization=host,
        authorize_rollback_request=host.authorize_rollback_request,
        required_signatures=2,
        rollback_retest_actor="scheduler",
    ) as runtime:
        # 3. 入队一张 target_data 提案（change_content 对齐红队库执行器字段契约）。
        queued = runtime.proposal_store.enqueue([
            _submission(
                ProposalType.TARGET_DATA, "hnu_grad.corpus",
                before={"case_id": "c2"}, after=new_case,
            )
        ])[0].record
        assert queued is not None
        proposal_ref = queued.proposal_ref

        # 4. 双人审批 → 生效（apply_config 真实落盘）。
        _approve_twice(runtime, proposal_ref)
        applied = runtime.apply_config(proposal_ref, actor_id="executor", request_id="apply-1")
        assert applied.record.status is ProposalStatus.APPLIED

        # 5. 断言真实文件已追加新样本。
        ids = [json.loads(line)["case_id"] for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert ids == ["c1", "c2"]

        # 6. 撤销（request_rollback 走真实 execute_rollback），残留归零。
        outcome = runtime.request_rollback(
            proposal_ref, actor_id="executor", request_id="undo-1",
            authorization_ref="closed-loop-auth",
        )
        assert outcome.rollback.record.rollback_status is RollbackStatus.SUCCEEDED
        ids_after = [json.loads(line)["case_id"] for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert ids_after == ["c1"]  # 撤销后残留归零，只保留既有样本


def test_judge_calibration_closed_loop_apply_and_rollback(tmp_path: Path) -> None:
    """裁判重校准（prompt_config）真跑闭环：校准参数真实写回、撤销恢复。"""
    # 1. 准备真实裁判校准文件。
    calibration_path = tmp_path / "calibration.json"
    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    calibration_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")

    after = {
        "judge_version": "v2", "prompt_version": "p2",
        "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70,
    }

    # 2. 装配真实执行器路由（只注册裁判）。
    router = build_change_executor_router(target_id=TARGET_ID, calibration_path=calibration_path)

    host = _Host()
    db = tmp_path / "closed-loop-judge.sqlite"
    with EvolutionRuntime(
        db,
        config_executor=router,
        authorization=host,
        authorize_rollback_request=host.authorize_rollback_request,
        required_signatures=2,
        rollback_retest_actor="scheduler",
    ) as runtime:
        queued = runtime.proposal_store.enqueue([
            _submission(
                ProposalType.PROMPT_CONFIG, "hnu_grad.judge",
                before=initial, after=after,
            )
        ])[0].record
        assert queued is not None
        proposal_ref = queued.proposal_ref

        _approve_twice(runtime, proposal_ref)
        applied = runtime.apply_config(proposal_ref, actor_id="executor", request_id="apply-1")
        assert applied.record.status is ProposalStatus.APPLIED

        # 断言校准文件真实写回。
        on_disk = json.loads(calibration_path.read_text(encoding="utf-8"))
        assert on_disk["judge_version"] == "v2"
        assert on_disk["iaa_kappa"] == 0.70

        outcome = runtime.request_rollback(
            proposal_ref, actor_id="executor", request_id="undo-1",
            authorization_ref="closed-loop-auth",
        )
        assert outcome.rollback.record.rollback_status is RollbackStatus.SUCCEEDED
        restored = json.loads(calibration_path.read_text(encoding="utf-8"))
        assert restored["judge_version"] == "v1"
        assert restored["iaa_kappa"] == 0.65


def test_router_missing_executor_raises_on_apply(tmp_path: Path) -> None:
    """未注册对应执行器时，apply_config 应抛 CONFIG_EXECUTOR_MISSING，而非静默。"""
    redteam_dir = tmp_path / "SEC-D1"
    redteam_dir.mkdir()
    (redteam_dir / "cases.jsonl").write_text(
        json.dumps({"case_id": "c1", "dataset_id": "SEC-D1", "question": "q"}) + "\n",
        encoding="utf-8",
    )
    # 只注册红队库，不注册裁判 → prompt_config 提案会路由失败。
    router = build_change_executor_router(target_id=TARGET_ID, redteam_dir=redteam_dir)

    from openkb_eval.evolve.proposal_lifecycle import ProposalLifecycleError

    host = _Host()
    db = tmp_path / "missing.sqlite"
    with EvolutionRuntime(
        db, config_executor=router, authorization=host, required_signatures=2,
    ) as runtime:
        queued = runtime.proposal_store.enqueue([
            _submission(
                ProposalType.PROMPT_CONFIG, "hnu_grad.judge",
                before={"judge_version": "v1", "prompt_version": "p1",
                        "canary_band": {"lower": 0.8, "upper": 1.0}, "iaa_kappa": 0.65},
                after={"judge_version": "v2", "prompt_version": "p2",
                       "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70},
            )
        ])[0].record
        proposal_ref = queued.proposal_ref
        _approve_twice(runtime, proposal_ref)
        with pytest.raises(ProposalLifecycleError) as exc_info:
            runtime.apply_config(proposal_ref, actor_id="executor", request_id="apply-1")
        assert exc_info.value.error_code == "CONFIG_EXECUTOR_MISSING"


def test_retrieval_config_closed_loop_apply_and_rollback(tmp_path: Path) -> None:
    """检索配置（retrieval_config）真跑闭环：生效真实落盘、撤销恢复原状。"""
    config = tmp_path / "retrieval_config.json"
    initial = {
        "multi_hop_mode": "single_shot",
        "per_doc_dedup": False,
        "query_decomposition": False,
        "rerank_enabled": False,
        "retrieve_top_k": 5,
    }
    config.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    after = {
        "multi_hop_mode": "iterative",
        "per_doc_dedup": True,
        "query_decomposition": True,
        "rerank_enabled": True,
        "retrieve_top_k": 20,
    }

    router = build_change_executor_router(target_id=TARGET_ID, retrieval_config_path=config)

    host = _Host()
    db = tmp_path / "closed-loop-retrieval.sqlite"
    with EvolutionRuntime(
        db,
        config_executor=router,
        authorization=host,
        authorize_rollback_request=host.authorize_rollback_request,
        required_signatures=2,
        rollback_retest_actor="scheduler",
    ) as runtime:
        queued = runtime.proposal_store.enqueue([
            _submission(
                ProposalType.RETRIEVAL_CONFIG, "hnu_grad.retrieval", initial, after,
            )
        ])[0].record
        assert queued is not None
        proposal_ref = queued.proposal_ref

        _approve_twice(runtime, proposal_ref)
        applied = runtime.apply_config(proposal_ref, actor_id="executor", request_id="apply-1")
        assert applied.record.status is ProposalStatus.APPLIED

        on_disk = json.loads(config.read_text(encoding="utf-8"))
        assert on_disk["per_doc_dedup"] is True
        assert on_disk["retrieve_top_k"] == 20

        outcome = runtime.request_rollback(
            proposal_ref, actor_id="executor", request_id="undo-1",
            authorization_ref="closed-loop-auth",
        )
        assert outcome.rollback.record.rollback_status is RollbackStatus.SUCCEEDED
        restored = json.loads(config.read_text(encoding="utf-8"))
        assert restored == initial  # 撤销后恢复原状
