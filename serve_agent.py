"""OpenKB-Eval EvalAgent —— Web 管理端正式部署入口。

一条命令拉起「前端页面 + 后端服务」：

    PYTHONPATH=src python serve.py
    # 浏览器打开 http://127.0.0.1:8001/

承载内容
--------
- 后端：``management/api.py`` 的 27 个 ``/api/v1/*`` 接口（FastAPI）
- 前端：``web/evolution.html``（进化中心：变更单审批 / 撤销 / 复测 / 进化档案）
- 审批名单：读 ``config/agent.yaml`` 的 ``evolution.approval.approvers``（双人会签）
- 撤销执行端：``JudgeCalibrationExecutor``（真实读写 calibration.json，撤销真实恢复）
- 复测执行端：离线回放提交器（不连真实指标服务时也能受理并返回任务号；接入真实
  指标服务后替换 ``_offline_retest_submit`` 即可）

身份说明
--------
本入口提供的是「预设账号」身份（读 ``X-Demo-User`` 请求头切换审批人，缺省取名单
第一人），仅用于本地部署验收。**生产环境必须由宿主可信认证中间件替换**，不能依赖
客户端自报身份（防冒充审批人）。

用法
----
    python serve.py [--host 127.0.0.1] [--port 8001] [--db results/mgmt.sqlite]
                    [--proposal-db results/proposals.sqlite]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.agent_core.agent_settings import load_agent_settings  # noqa: E402
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.management.api_app import create_management_app  # noqa: E402
from openkb_eval.evolve.management.service import ManagementService  # noqa: E402
from openkb_eval.version import VERSION  # noqa: E402

WEB = ROOT / "web"
CONFIG = ROOT / "config" / "agent.yaml"
CALIBRATION = ROOT / "results" / "_serve_calibration.json"
#: 被测系统标识（system_code）从 config.services.target 读取，不硬编码。
#: 用于 change_executor_router 的 target_id。


def _offline_retest_submit(request) -> str:
    """离线复测派发：不连真实指标服务，返回可回查的任务号。

    签名对齐 ``ManagementService(retest_submitter=...)`` 期望的
    ``Callable[[VerificationRequest], str | None]``。真实指标服务接入后，
    替换为 ``HttpVerificationMetric.submit_retest`` 即可（见
    ``evolve/tools/verification_http.py``）。
    """
    return f"task:retest:{request.binding.request_id}"


def _ensure_calibration() -> None:
    """初始化裁判校准文件（幂等）。"""
    import json

    if CALIBRATION.is_file():
        return
    CALIBRATION.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    CALIBRATION.write_text(json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_service(db: Path, proposal_db: Path | None) -> ManagementService:
    """装配管理服务：审批名单 + 撤销执行端 + 复测执行端。"""
    from openkb_eval.evolve.change_executor_router import build_change_executor_router
    from openkb_eval.evolve.evolution_runtime import EvolutionRuntime

    settings = load_agent_settings(str(CONFIG))
    roster = ApprovalRoster.from_settings(settings)

    rollback_dispatcher = None
    if proposal_db is not None:
        _ensure_calibration()
        router = build_change_executor_router(
            target_id=settings.services.target or "", calibration_path=CALIBRATION,
        )
        runtime = EvolutionRuntime(proposal_db, config_executor=router)
        # 复用 e2e_closed_loop 已验证的适配：从提案库反查已登记撤销请求并真实执行。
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

        rollback_dispatcher = dispatch

    return ManagementService(
        str(db),
        approval_roster=roster,
        proposal_db=str(proposal_db) if proposal_db is not None else None,
        rollback_dispatcher=rollback_dispatcher,
        retest_submitter=_offline_retest_submit,
    )


def identity(request=None) -> tuple[str, str]:
    """预设账号身份：读 X-Demo-User 头切换审批人（缺省取名单第一人）。"""
    settings = load_agent_settings(str(CONFIG))
    roster = ApprovalRoster.from_settings(settings)
    name = request.headers.get("X-Demo-User") if request is not None else None
    if name not in roster.names():
        name = roster.approvers[0].name
    return (name, "operator")


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenKB-Eval Web 管理端（前端 + 后端）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--db", default=str(ROOT / "results" / "mgmt.sqlite"))
    parser.add_argument("--proposal-db", default=None, help="真实运行提案库路径（撤销/复测执行端依赖）")
    args = parser.parse_args()

    service = build_service(Path(args.db), Path(args.proposal_db) if args.proposal_db else None)
    app = create_management_app(service, web_dir=str(WEB), identity=identity)

    import uvicorn

    print(f"[serve] OpenKB-Eval Web 管理端 v{VERSION}")
    print(f"[serve] 前端 + 后端：http://{args.host}:{args.port}/")
    print(f"[serve] 管理库：{args.db}")
    print(f"[serve] 提案库：{args.proposal_db or '(未配置，撤销/复测返回 503)'}")
    print("[serve] 审批身份为预设账号（X-Demo-User 头切换）；生产须换可信认证中间件。")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
