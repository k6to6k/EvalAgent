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
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from openkb_eval.agent_core.agent_settings import load_agent_settings  # noqa: E402
from openkb_eval.evolve.approval_guard import ApprovalRoster  # noqa: E402
from openkb_eval.evolve.management.api_app import create_management_app  # noqa: E402
from openkb_eval.evolve.management.service import (  # noqa: E402
    ManagementService,
    run_shared_diagnostics,
)
from openkb_eval.version import VERSION  # noqa: E402

WEB = ROOT / "web"
CONFIG = ROOT / "config" / "agent.yaml"
CALIBRATION = ROOT / "results" / "_serve_calibration.json"
RETRIEVAL_CONFIG = ROOT / "results" / "wiki_retrieval_config.json"
#: 被测系统标识（system_code）从 config.services.target 读取，不硬编码。
#: 用于 change_executor_router 的 target_id。


class _OperatorAuthorization:
    """管理端演示授权：审批角色来自名单；执行/验证/判定/撤销授予操作员。

    生产环境须由宿主可信认证中间件替换（见本文件身份说明），此处只满足本地验收
    「双人审批 + 确定性生效/撤销」的闭环演示。
    """

    def __init__(self, roster: ApprovalRoster) -> None:
        self._roster = roster

    def approval_role(self, actor_id: str, source: Any) -> str | None:
        return self._roster.role_of(actor_id)

    def authorize_executor(self, actor_id: str, source: Any) -> bool:
        return True

    def authorize_verification(self, actor_id: str, source: Any) -> bool:
        return True

    def authorize_judgment(self, actor_id: str, source: Any) -> bool:
        return True

    def authorize_rollback(self, actor_id: str, source: Any, receipt: Any) -> bool:
        return True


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


def _ensure_retrieval_config() -> None:
    """初始化检索配置状态文件（幂等）—— ``RetrievalConfigExecutor`` 的真实对象。"""
    import json

    if RETRIEVAL_CONFIG.is_file():
        return
    RETRIEVAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "multi_hop_mode": "single_shot",
        "per_doc_dedup": False,
        "query_decomposition": False,
        "rerank_enabled": False,
        "retrieve_top_k": 5,
    }
    RETRIEVAL_CONFIG.write_text(
        json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


def _build_verification_metric(settings: Any, current_version: Any) -> Any:
    """构建真实复测入口：``HttpVerificationMetric`` → 指标服务 8782。

    复测指标 = ``recall_in_domain``（QA-D1 / wiki-v1，192 题，formal 可报）；规则
    ``WIKI-ID-RECALL-OK``（阈值 0.99，0.984 命中）已把它设为立案指标。system_version
    用检索配置状态摘要（``RetrievalConfigExecutor.current_version``），复测前后一致即视为同版本。
    """
    import httpx

    from openkb_eval.agent_core.models import DatasetRef, TriggerLevel
    from openkb_eval.evolve.tools.metric_http import VerificationTransport
    from openkb_eval.evolve.tools.verification_http import HttpVerificationMetric
    from openkb_eval.evolve.verification_metric import VerificationScope

    m = settings.services.metric
    token = os.environ.get(m.token_env, "") if m.token_env else ""
    client = httpx.Client(
        base_url=m.base_url, follow_redirects=False, trust_env=False,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    transport = VerificationTransport(client=client, timeout_s=m.timeout_s or 30)
    scope = VerificationScope(
        target_id=settings.services.target,
        adapter_id=settings.services.adapter_id,
        track=settings.services.track,
        datasets=(DatasetRef(dataset_id="QA-D1", dataset_version="wiki-v1"),),
        sampling_ref="all",
    )
    return HttpVerificationMetric(
        transport, scope=scope, metric_ids=["recall_in_domain"], level=TriggerLevel.T2,
        baseline_version=lambda _task_id, _batch_id: current_version(),
        current_version=current_version,
    )


def build_service(db: Path, proposal_db: Path | None) -> ManagementService:
    """装配管理服务：审批名单 + 生效/撤销执行端 + 复测执行端。"""
    from openkb_eval.evolve.change_executor_router import (
        build_change_executor_router,
        rollback_dispatcher_for,
    )
    from openkb_eval.evolve.evolution_runtime import EvolutionRuntime

    settings = load_agent_settings(str(CONFIG))
    roster = ApprovalRoster.from_settings(settings)

    rollback_dispatcher = None
    on_approved = None
    retest_submitter = _offline_retest_submit
    retest_lookup = None
    retest_baseline = None
    if proposal_db is not None:
        _ensure_calibration()
        _ensure_retrieval_config()
        router = build_change_executor_router(
            target_id=settings.services.target or "",
            calibration_path=CALIBRATION,
            retrieval_config_path=RETRIEVAL_CONFIG,
        )
        runtime = EvolutionRuntime(
            proposal_db,
            config_executor=router,
            authorization=_OperatorAuthorization(roster),
            authorize_rollback_request=lambda _request, _submission: True,
            required_signatures=2,
            rollback_retest_actor="scheduler",
        )
        # 撤销：经 runtime.request_rollback 走真实执行器（apply 的 config_executor 已绑定撤销）。
        rollback_dispatcher = rollback_dispatcher_for(runtime)

        def _apply(proposal_ref: str, actor: str) -> None:
            # 会签达门槛 → APPROVED 后立即真实生效（register_implementation + apply + refresh）。
            runtime.apply_config(proposal_ref, actor_id=actor, request_id=f"apply:{proposal_ref}")

        on_approved = _apply

        # 真实复测入口（recall_in_domain，可报指标）→ 复测→归档。
        from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor

        retrieval_executor = RetrievalConfigExecutor(
            RETRIEVAL_CONFIG, target_id=settings.services.target or "", component="retrieval",
        )
        metric = _build_verification_metric(settings, retrieval_executor.current_version)
        retest_submitter = metric.submit_retest
        retest_lookup = metric.lookup_retest
        retest_baseline = metric.read_baseline

    return ManagementService(
        str(db),
        approval_roster=roster,
        proposal_db=str(proposal_db) if proposal_db is not None else None,
        rollback_dispatcher=rollback_dispatcher,
        retest_submitter=retest_submitter,
        retest_lookup=retest_lookup,
        retest_baseline=retest_baseline,
        on_approved=on_approved,
        runner=run_shared_diagnostics,
        evidence_dir=ROOT / "results" / "evidence",
        async_diagnostics=True,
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
