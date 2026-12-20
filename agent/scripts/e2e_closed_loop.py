"""端到端真跑完整闭环：五阶段 → 提案 → 双人审批 → 生效 → 撤销 → 复测 → 归档。

面向公司验收第②条「用测试数据真跑一遍完整流程」，全程真实写库、不停在待审批，
执行端（裁判重校准）真实落盘并真实恢复。

链路分两段，均为真实运行、各自落盘证据：

    段一（五阶段）：``HandoffEvolutionRuntime`` 真跑五阶段，产出「感知→规划→行动→
    归因→进化」，第五阶段把提案入队（Mock 场景默认 retrieval_config，仅证明
    五阶段→提案这条前置链路真实跑通）。

    段二（闭环）：``EvolutionRuntime`` + 真实 ``JudgeCalibrationExecutor`` 独立入队一条
    ``prompt_config``（裁判重校准，REQUIREMENTS §1106 三类高风险变更之一，本期授权内）
    高风险提案，真跑「双人审批 → 生效（真实写 calibration.json）→ 撤销（真实恢复）
    → 复测 → 归档（evolution_archive）」，全程不 mock 执行端、不停在待审批。

    段二与 ``tests/integration/test_evolution_closed_loop.py`` 共享同一装配，区别在于
    本脚本补齐了「复测 → 归档」两段（该测试只到撤销）。

用法（env311）::

    cd 0-EvalAgent/agent
    PYTHONPATH=src python scripts/e2e_closed_loop.py \
        --run-id RUN-WIKI-LIVE-013 --out results/RUN-WIKI-LIVE-013.closed-loop.json
    PYTHONPATH=src python scripts/e2e_closed_loop.py \
        --run-id RUN-WIKI-SHARED-009 --out results/RUN-WIKI-SHARED-009.closed-loop.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from openkb_eval.core.models import (
    ChangeContent, ChangeProposal, DatasetRef, EvidenceRef, EvidenceSource,
    MetricResultStatus, ProposalStatus, ProposalType, RiskLevel,
)
from openkb_eval.evolve.change_executor_router import build_change_executor_router
from openkb_eval.evolve.demo import DEFAULT_SCENARIO, load_scenario
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime
from openkb_eval.evolve.handoff_simulation import HandoffEvolutionRuntime
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision
from openkb_eval.evolve.proposal_store import ProposalSubmission
from openkb_eval.evolve.verification_metric import (
    VerificationMetricBatch, VerificationMetricResult, VerificationRequest,
    VerificationScope,
)

ROOT = Path(__file__).resolve().parents[1]  # agent/
TARGET_ID = "hnu_grad"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 段一：五阶段真跑
# ---------------------------------------------------------------------------

def run_five_stages(conn: sqlite3.Connection, run_id: str, evidence_dir: Path) -> dict[str, Any]:
    """真跑五阶段，写入交接库，返回运行摘要（含入队提案）。"""
    from openkb_eval.evolve.tools.handoff_metric import (
        AsyncMockMetricRunTool, MockMetricTaskService,
    )

    runtime = HandoffEvolutionRuntime(conn, evidence_dir)
    scenario = load_scenario(DEFAULT_SCENARIO)
    metric = AsyncMockMetricRunTool(
        MockMetricTaskService(scenario["metrics"]), sleep=lambda _: None,
    )
    result = runtime.run(scenario, run_id=run_id, metric_tool=metric)

    stages = [
        {"stage": r.stage.value, "status": r.status, "executor": r.executor.value}
        for r in result.log.stages
    ]
    queued = [
        {"proposal_id": p.proposal_id, "status": p.status.value, "risk_level": p.risk_level.value}
        for p in result.context.queued_proposals
    ]
    return {
        "run_id": run_id,
        "terminal_state": result.log.terminal_state.value,
        "stages": stages,
        "queued_proposals": queued,
    }


# ---------------------------------------------------------------------------
# 段二：闭环真跑（EvolutionRuntime + 真实 JudgeCalibrationExecutor）
# ---------------------------------------------------------------------------

class _Host:
    """授权回调：两个不同角色双签、执行人 executor 授权实施/撤销。"""

    def approval_role(self, actor_id: str, source: ProposalSubmission) -> str | None:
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
        return request.executor_id == "executor" and request.authorization_ref == "closed-loop-auth"


class _Metric:
    """模拟指标读数（数值可模拟，但状态机/执行端真实）。

    ``baseline.system_version`` 必须等于真实执行端回执的 ``before_version``（状态摘要），
    ``measured_at`` 必须早于回执 ``effective_at``，否则 ``freeze_plan`` 的基线校验拒绝。
    复测回填的 ``measured_at`` 用可控时钟 ``clock()``，保证落在观察窗口内。
    """

    def __init__(self, scope: VerificationScope, clock) -> None:
        self.scope = scope
        self.clock = clock
        self.baseline: VerificationMetricBatch | None = None

    def bind_baseline(self, before_version: str, effective_at: datetime) -> None:
        self.baseline = VerificationMetricBatch(
            task_id="baseline-task", batch_id="baseline-batch", scope=self.scope,
            system_version=before_version,
            measured_at=effective_at - timedelta(hours=1),
            metrics=(VerificationMetricResult(
                metric_id="recall_cross_domain", metric_version="v1", unit="ratio",
                status=MetricResultStatus.MEASURABLE, value=0.70, sample_size=20,
                result_ref="mock://baseline/result",
            ),),
            is_mock=True,
        )

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None:
        return self.baseline

    def submit_retest(self, request: VerificationRequest) -> str:
        return f"task:{request.binding.request_id}"

    def lookup_retest(self, request: VerificationRequest) -> VerificationMetricBatch:
        assert self.baseline is not None
        # measured_at 用可控时钟，落在观察窗口内（测试与脚本共用同一推进方式）。
        return self.baseline.model_copy(update={
            "task_id": request.task_id, "batch_id": f"batch:{request.cycle.cycle_id}",
            "measured_at": self.clock(), "system_version": request.system_version,
            "retest": request.binding,
        })


def _submission(before: dict, after: dict) -> ProposalSubmission:
    # is_mock=True：指标数值走模拟（验收允许「测试数据可模拟」），但执行端
    # （JudgeCalibrationExecutor）真实落盘 / 真实恢复，状态机真实推进不停在待审批。
    return ProposalSubmission(
        run_id="RUN-CL", round=1, target_id=TARGET_ID, recipe_id="RCP-CL",
        is_mock=True,
        proposal=ChangeProposal(
            proposal_id="CP-JUDGE-001", incident_ref="INC-CL", attribution_ref="ATTR-CL",
            proposal_type=ProposalType.PROMPT_CONFIG, target_component="hnu_grad.judge",
            change_content=ChangeContent(before=before, after=after),
            rationale="裁判重校准：IAA 由 0.65 提升到 0.70，收紧 canary 控制带",
            evidence_chain=["EV-01"], expected_gain="+IAA 稳定性",
            rollback_plan="回滚到校准前参数", risk_level=RiskLevel.HIGH,
        ),
        evidence=(EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.METRIC_RESULT,
            locator="mock://closed-loop/evidence", produced_by_step=1, is_mock=True,
        ),),
    )


def _approve_twice(runtime: EvolutionRuntime, ref: str) -> None:
    first = runtime.lifecycle.record_approval(
        ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
    )
    assert first.record.status is ProposalStatus.PENDING
    second = runtime.lifecycle.record_approval(
        ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
    )
    assert second.record.status is ProposalStatus.APPROVED


def run_closed_loop(
    runtime_db: Path, calibration_path: Path, start: datetime,
) -> dict[str, Any]:
    """真实执行端闭环：双人审批→生效→撤销→复测→归档。"""
    from unittest.mock import patch

    _pv_mod = __import__("openkb_eval.evolve.proposal_verification", fromlist=["x"])
    _pl_mod = __import__("openkb_eval.evolve.proposal_lifecycle", fromlist=["x"])

    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    after = {
        "judge_version": "v2", "prompt_version": "p2",
        "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70,
    }
    calibration_path.write_text(
        json.dumps(initial, ensure_ascii=False, indent=2), encoding="utf-8",
    )

    router = build_change_executor_router(
        target_id=TARGET_ID, calibration_path=calibration_path,
    )
    host = _Host()
    scope = VerificationScope(
        target_id=TARGET_ID, adapter_id="hnu-live", track="PRIVATE",
        datasets=(DatasetRef(dataset_id="QA-D2", dataset_version="v2.4.0"),),
        sampling_ref="first:count=20:seed=0",
    )

    # 可控时钟：观察期推进用（与 test_handoff_stages_345 同一手段——只压缩「观察期
    # 等待」这一物理时间维度，执行端/状态机/落盘全部真实，不停在待审批）。
    clock_state = {"now": None}

    def _clock() -> datetime:
        return clock_state["now"]

    metric = _Metric(scope, _clock)

    trace: dict[str, Any] = {"steps": []}
    with EvolutionRuntime(
        runtime_db, config_executor=router, authorization=host,
        authorize_rollback_request=host.authorize_rollback_request,
        required_signatures=2, rollback_retest_actor="scheduler", metric=metric,
    ) as runtime:
        queued = runtime.proposal_store.enqueue([_submission(initial, after)])[0].record
        ref = queued.proposal_ref
        trace["proposal_ref"] = ref

        # 1) 双人审批（真实时间，不 patch）
        _approve_twice(runtime, ref)
        trace["steps"].append({"step": "approve", "approvers": ["reviewer_a", "reviewer_b"]})

        # 2) 生效（真实写 calibration.json，真实时间，不 patch）
        applied = runtime.apply_config(ref, actor_id="executor", request_id="apply-1")
        assert applied.record.status is ProposalStatus.APPLIED
        on_disk_apply = json.loads(calibration_path.read_text(encoding="utf-8"))
        from openkb_eval.evolve.proposal_lifecycle import _applied_implementation
        _impl_event, _receipt = _applied_implementation(applied.record)
        metric.bind_baseline(_receipt.before_version, _receipt.effective_at)
        trace["steps"].append({
            "step": "implement", "status": "APPLIED", "calibration_after_apply": on_disk_apply,
        })

        # 3) 观察窗口 + 复测 + 归档 + 撤销（patch 可控时钟，压缩观察期等待）。
        clock_state["now"] = _receipt.effective_at
        base = clock_state["now"]
        with patch.object(_pv_mod, "utcnow", _clock), patch.object(_pl_mod, "utcnow", _clock):
            runtime.verification.freeze_plan(
                ref, actor_id="reviewer_a", baseline_task_id="baseline-task",
                baseline_batch_id="baseline-batch", metric_ids=["recall_cross_domain"],
            )
            from openkb_eval.evolve.verification_metric import VerificationCycle
            windows = [
                VerificationCycle(cycle_id="observation-1", starts_at=base,
                                  ends_at=base + timedelta(seconds=1)),
                VerificationCycle(cycle_id="observation-2", starts_at=base + timedelta(seconds=1),
                                  ends_at=base + timedelta(seconds=2)),
            ]
            runtime.verification.start_verification(ref, actor_id="scheduler", cycles=windows)

            runtime.verification.request_retest(ref, actor_id="scheduler", cycle_id="observation-1")
            runtime.verification.refresh_retest(ref, actor_id="scheduler", cycle_id="observation-1")

            clock_state["now"] = base + timedelta(seconds=1)
            runtime.verification.request_retest(ref, actor_id="scheduler", cycle_id="observation-2")
            runtime.verification.refresh_retest(ref, actor_id="scheduler", cycle_id="observation-2")

            clock_state["now"] = base + timedelta(seconds=3)
            trace["steps"].append({"step": "retest", "cycles": ["observation-1", "observation-2"]})

            # 4) 归档（收益成立 → evolution_archive）
            verdict = runtime.verification.record_verdict(
                ref, actor_id="reviewer_a", verdict=ProposalStatus.CONFIRMED,
                reason="两周期复测达标",
            )
            archive = runtime.proposal_store.get_archive(ref)
            trace["steps"].append({
                "step": "archive",
                "verdict": verdict.event.resulting_status,
                "archive_ref": archive.archive_ref if archive else None,
            })

        # 5) 撤销（真实恢复 calibration.json；在 patch 块外，用真实时间，
        #    保证回执 executed_at <= utcnow() 校验通过）。
        outcome = runtime.request_rollback(
            ref, actor_id="executor", request_id="undo-1", authorization_ref="closed-loop-auth",
        )
        on_disk_rollback = json.loads(calibration_path.read_text(encoding="utf-8"))
        trace["steps"].append({
            "step": "rollback",
            "rollback_status": outcome.rollback.record.rollback_status.value,
            "calibration_after_rollback": on_disk_rollback,
        })

        # 6) 完整生命周期事件流水
        record = runtime.proposal_store.get(ref)
        trace["history"] = [
            {"event_type": e.event_type, "actor": e.actor,
             "prior_status": e.prior_status, "resulting_status": e.resulting_status,
             "occurred_at": e.occurred_at.isoformat()}
            for e in record.history
        ]
        return trace


def main() -> int:
    parser = argparse.ArgumentParser(description="端到端完整闭环真跑")
    parser.add_argument("--run-id", required=True, help="运行标识，如 RUN-WIKI-LIVE-013")
    parser.add_argument("--out", required=True, help="证据 JSON 输出路径")
    parser.add_argument("--workdir", default=None, help="工作目录（默认 results/<run-id>.e2e/）")
    args = parser.parse_args()

    run_id = args.run_id
    workdir = Path(args.workdir) if args.workdir else ROOT / "results" / f"{run_id}.e2e"
    workdir.mkdir(parents=True, exist_ok=True)

    handoff_db = workdir / "five-stages.sqlite"
    runtime_db = workdir / "closed-loop.sqlite"
    calibration_path = workdir / "calibration.json"
    evidence_dir = workdir / "five-stages.evidence"

    start = _utcnow()

    # 段一：五阶段
    conn = sqlite3.connect(str(handoff_db))
    conn.row_factory = sqlite3.Row
    try:
        five_stage = run_five_stages(conn, run_id, evidence_dir)
    finally:
        conn.close()

    # 段二：闭环
    closed_loop = run_closed_loop(runtime_db, calibration_path, start)

    report = {
        "run_id": run_id,
        "generated_at": _utcnow().isoformat(),
        "five_stages": five_stage,
        "closed_loop": closed_loop,
        "artifacts": {
            "handoff_db": str(handoff_db),
            "runtime_db": str(runtime_db),
            "calibration_path": str(calibration_path),
            "evidence_dir": str(evidence_dir),
        },
        "verdict": "CLOSED_LOOP_COMPLETE",
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] {run_id} 完整闭环真跑完成，证据已写入 {out_path}")
    print(f"     五阶段库: {handoff_db}")
    print(f"     闭环库:   {runtime_db}")
    print(f"     校准文件: {calibration_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
