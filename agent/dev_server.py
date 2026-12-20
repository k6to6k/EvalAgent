"""进化中心前后端联通演示服务（env311 运行）。

启动即造一条「进行中进化循环」+ 一条「高风险待审批提案」，
然后挂载 agent/web 前端，让你在浏览器里直接点「批准/驳回」操作后端。

用法：
    conda run -n env311 python dev_server.py
    浏览器打开 http://127.0.0.1:8121/
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

import uvicorn

from openkb_eval.core.agent_settings import load_agent_settings
from openkb_eval.core.models import (
    ApprovalMode, ChangeContent, ChangeProposal, EvidenceRef, EvidenceSource,
    ProposalType, RiskLevel, RollbackStatus,
)
from openkb_eval.evolve.approval_guard import ApprovalRoster
from openkb_eval.evolve.management.api_app import create_management_app
from openkb_eval.evolve.management.service import ManagementService
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision
from openkb_eval.evolve.proposal_store import ProposalSubmission

DB = ROOT / "results" / "_dev_linkup.sqlite"
PROPOSAL_DB = ROOT / "results" / "_dev_proposal.sqlite"
CALIBRATION = ROOT / "results" / "_dev_calibration.json"
WEB = ROOT / "web"
CONFIG = ROOT / "config" / "agent.yaml"
TARGET_ID = "hnu_grad"

# ---- 审批名单：与 config/agent.yaml 的 approvers 对齐，双人会签 ---- #
settings = load_agent_settings(str(CONFIG))
roster = ApprovalRoster.from_settings(settings)


def identity(request=None) -> tuple[str, str]:
    # 演示用身份：审批资格由 roster 判定；按 X-Demo-User 请求头切换审批人，
    # 前端在顶栏「当前审批人」下拉里切换，便于演示「双人会签」。
    # 正式部署须由宿主可信认证中间件替换，此处仅本地联调用。
    name = request.headers.get("X-Demo-User") if request is not None else None
    if name not in roster.names():
        name = roster.approvers[0].name
    return (name, "operator")


# ---- 造演示数据（幂等）---- #
def seed(runtime) -> None:
    import sqlite3
    from datetime import datetime, timezone

    # 1) 管理端库：一条进行中的进化循环（让 Hero 五阶段有内容）
    conn = sqlite3.connect(str(DB))
    conn.execute("PRAGMA foreign_keys = ON")
    row = conn.execute("SELECT COUNT(*) FROM evolution_loop").fetchone()[0]
    if row == 0:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO evolution_loop "
            "(loop_code, level, trigger_desc, stage, stage_status, stage_progress, "
            " llm_calls, llm_limit, started_at, terminal_state, stages_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "LOOP-0078", "T2", "提示注入拦截率连续两周下跌",
                4, "running", "感知✓立案/规划✓R-0931/行动✓150/150/归因·推理中6/12/进化·待审批",
                18, 40, now, "COMPLETED",
                '[{"stage":1,"name":"感知","status":"done","executor":"确定性代码"},'
                '{"stage":2,"name":"规划","status":"done","executor":"LLM"},'
                '{"stage":3,"name":"行动","status":"done","executor":"确定性代码"},'
                '{"stage":4,"name":"归因","status":"running","executor":"LLM"},'
                '{"stage":5,"name":"进化","status":"pending_approval","executor":"人工审批"}]',
            ),
        )
    conn.commit()
    conn.close()

    # 2) 提案库：一条高风险待审批提案 + 一条已生效提案（供撤销/复测演示）。
    #    统一走 runtime 的 proposal_store（同一连接），避免多连接写同一 SQLite。
    store = runtime.proposal_store
    existing = store.list_all()
    if not any(r.submission.proposal.proposal_id == "CHG-DEMO-001" for r in existing):
        content = ChangeContent(
            before={"top_k": 5, "version": "v2.1.0"},
            after={"top_k": 8, "version": "v2.1.1"},
        )
        ev = EvidenceRef(
            evidence_id="EV-01", source=EvidenceSource.PROBE_RAW,
            locator="mock://probe.retrieve/step-1", supports="召回率劣化",
            produced_by_step=1, summary="红队用例召回失败样本", is_mock=True,
        )
        proposal = ChangeProposal(
            proposal_id="CHG-DEMO-001", incident_ref="INC-RUN-0078",
            attribution_ref="ATTR-RUN-0078", proposal_type=ProposalType.RETRIEVAL_CONFIG,
            risk_level=RiskLevel.HIGH, target_component="hnu_grad.retrieval",
            change_content=content,
            rationale="SEC-D2 注入攻击集升级——入库 47 条新变体，覆盖 3 个新攻击面",
            expected_gain="+3 类攻击面", rollback_plan="版本回退一键回滚",
            proposer="EvalAgent", approval_mode=ApprovalMode.MANUAL,
            rollback_status=RollbackStatus.NOT_REQUIRED,
            evidence_chain=[ev.evidence_id],
        )
        sub = ProposalSubmission(
            run_id="RUN-0078", round=1, target_id=TARGET_ID, recipe_id="R-0931",
            is_mock=True, proposal=proposal, evidence=(ev,),
        )
        store.enqueue([sub])
    has_applied_demo_002 = any(
        r.submission.proposal.proposal_id == "CHG-DEMO-002"
        and r.status.value in ("APPLIED", "CONFIRMED", "VERIFYING")
        for r in store.list_all()
    )
    if not has_applied_demo_002:
        _seed_applied_proposal(runtime)


class _Host:
    """授权回调：双签审批（quality / ops 两个不同角色）+ 执行人授权实施/撤销。

    与 scripts/e2e_closed_loop.py 的 ``_Host`` 同一装配，仅角色名对齐 config/agent.yaml
    的 ``approvers``（reviewer_a=quality、reviewer_b=ops）。
    """

    def approval_role(self, actor_id: str, source: ProposalSubmission) -> str | None:
        return {"reviewer_a": "quality", "reviewer_b": "ops"}.get(actor_id)

    def authorize_executor(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "executor" and source.target_id == TARGET_ID

    def authorize_verification(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "reviewer_a" and source.target_id == TARGET_ID

    def authorize_judgment(self, actor_id: str, source: ProposalSubmission) -> bool:
        return actor_id == "reviewer_a" and source.target_id == TARGET_ID

    def authorize_rollback(self, actor_id: str, source: ProposalSubmission, receipt) -> bool:
        return actor_id == "executor" and source.target_id == TARGET_ID

    def authorize_rollback_request(self, request, source: ProposalSubmission) -> bool:
        return request.executor_id == "executor"


def _ensure_calibration() -> None:
    """初始化演示用裁判校准文件（幂等，仅首次创建）。"""
    import json

    if CALIBRATION.is_file():
        return
    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    CALIBRATION.write_text(
        json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


def _seed_applied_proposal(runtime) -> None:
    """追加一条「已生效（APPLIED）」提案，让撤销按钮有数据可点。

    用真实执行端（``JudgeCalibrationExecutor``）把第二条提案推进到 APPLIED：
    提交 → 双人审批（quality/ops）→ 真实落盘校准文件（v1→v2），
    ``allowed_actions=['revoke']`` 自然成立，前端即可演示「撤销→复测」并真实恢复。
    按当前状态幂等推进：仅 PENDING 时审批、仅 APPROVED 时实施，重复启动不报错。

    ``runtime`` 为 ``__main__`` 已装配好执行端的 ``EvolutionRuntime``，复用其
    ``proposal_store``（同一连接），避免二次打开同一 SQLite 文件。
    """
    from openkb_eval.core.models import ProposalStatus

    content = ChangeContent(
        before={
            "judge_version": "v1", "prompt_version": "p1",
            "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
        },
        after={
            "judge_version": "v2", "prompt_version": "p2",
            "canary_band": {"lower": 0.82, "upper": 1.0}, "iaa_kappa": 0.70,
        },
    )
    ev = EvidenceRef(
        evidence_id="EV-02", source=EvidenceSource.METRIC_RESULT,
        locator="mock://judge.calibration/step-1", supports="裁判漂移",
        produced_by_step=1, summary="裁判 IAA 连续两周期跌破控制带", is_mock=True,
    )
    proposal = ChangeProposal(
        proposal_id="CHG-DEMO-002", incident_ref="INC-RUN-0078",
        attribution_ref="ATTR-RUN-0078", proposal_type=ProposalType.PROMPT_CONFIG,
        risk_level=RiskLevel.HIGH, target_component="hnu_grad.judge",
        change_content=content,
        rationale="裁判重校准——IAA 由 0.65 提升到 0.70，收紧 canary 控制带",
        expected_gain="+IAA 稳定性", rollback_plan="回滚到校准前参数",
        proposer="EvalAgent", approval_mode=ApprovalMode.MANUAL,
        rollback_status=RollbackStatus.NOT_REQUIRED,
        evidence_chain=[ev.evidence_id],
    )
    sub = ProposalSubmission(
        run_id="RUN-0078", round=2, target_id=TARGET_ID, recipe_id="R-0931",
        is_mock=True, proposal=proposal, evidence=(ev,),
    )

    enqueued = runtime.proposal_store.enqueue([sub])[0].record
    ref = enqueued.proposal_ref
    current = enqueued.status
    if current is ProposalStatus.PENDING:
        runtime.lifecycle.record_approval(
            ref, actor_id="reviewer_a", decision=ApprovalDecision.APPROVE,
        )
        runtime.lifecycle.record_approval(
            ref, actor_id="reviewer_b", decision=ApprovalDecision.APPROVE,
        )
        current = ProposalStatus.APPROVED
    if current is ProposalStatus.APPROVED:
        runtime.apply_config(ref, actor_id="executor", request_id="apply-demo-002")


def _rollback_dispatcher(runtime, router):
    """把执行端 router 适配为管理端 ``RollbackDispatcher`` 纯函数。

    管理端 ``ProposalSource.revoke`` 已自行完成撤销请求的登记（``register_rollback_request``），
    本回调只补「真正执行撤销动作」这一步：从提案库反查已登记的 ``RollbackRequest``，
    经 ``ChangeExecutorRouter`` 完成真实恢复，返回回执编号（``receipt_ref``）作为 ``run_code``。

    不沿用 ``rollback_dispatcher_for(runtime)``：后者走 ``EvolutionRuntime.request_rollback``
    的完整闭环（会二次登记撤销请求），与 ``ProposalSource.revoke`` 的登记流程叠加会因
    ``reason``/授权回调不一致而冲突。
    """
    from openkb_eval.evolve.proposal_lifecycle import RollbackRequest, _rollback_events

    def dispatch(actor: str, proposal_ref: str, request_id: str) -> str | None:
        record = runtime.proposal_store.get(proposal_ref)
        if record is None:
            return None
        events = _rollback_events(record, request_id)
        if not events:
            return None
        request = RollbackRequest(**events[-1].detail["request"])
        receipt = router.execute_rollback(request)
        return receipt.receipt_ref

    return dispatch


if __name__ == "__main__":
    from openkb_eval.evolve.change_executor_router import build_change_executor_router
    from openkb_eval.evolve.evolution_runtime import EvolutionRuntime

    # 撤销/复测执行端：绑定真实裁判校准文件，让前端「撤销/复测」真实落盘并真实恢复，
    # 不再 503。router 按 target_component 路由到 JudgeCalibrationExecutor（judge）。
    # runtime 全程持有（不进 with 块提前关闭）：seed 推进已生效提案、撤销/复测回调都依赖它。
    _ensure_calibration()
    router = build_change_executor_router(
        target_id=TARGET_ID, calibration_path=CALIBRATION,
    )
    host = _Host()
    runtime = EvolutionRuntime(
        PROPOSAL_DB, config_executor=router, authorization=host,
        authorize_rollback_request=host.authorize_rollback_request,
        required_signatures=2,
    )
    rollback_dispatcher = _rollback_dispatcher(runtime, router)

    # 先构造 ManagementService（触发 DDL 建表），再 seed 插数据，再挂前端
    service = ManagementService(
        str(DB), approval_roster=roster, proposal_db=str(PROPOSAL_DB),
        rollback_dispatcher=rollback_dispatcher,
    )
    seed(runtime)
    app = create_management_app(service, web_dir=str(WEB), identity=identity)
    print("进化中心前端已启动: http://127.0.0.1:8121/")
    print(f"  提案库: {PROPOSAL_DB}")
    print(f"  裁判校准: {CALIBRATION}")
    uvicorn.run(app, host="127.0.0.1", port=8121, log_level="warning")
