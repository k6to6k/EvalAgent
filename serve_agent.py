"""OpenKB-Eval EvalAgent —— Web 管理端统一装配入口（A 基线 + B 正式治理栈）。

默认使用 ``data/wiki_e2e/agent.wiki.yaml``（target=wiki_zh，与
``run_shared_diagnostics``、start_services.ps1 的 8120/8782/8790 同源），
通过已迁入的 B ``FormalManagementService`` 在同一管理库中完成：

    网页发起诊断 → 五阶段 → 主库 formal 提案 → 受权审批 → 真实执行器生效
    → 真实撤销 → 恢复复测/归档

统一提案来源
------------
只使用当前管理库的正式 handoff 生命周期；不再支持把 ``--proposal-db`` 指向
另一独立 ``SqliteProposalStore`` 后与主库混用。独立库/主库混用曾导致列表遮蔽、
同号错签、回调失效和撤销冲突，已由审核报告要求废止。若传入已废弃参数，程序
明确拒绝启动，而不是降级为假成功。

身份与部署边界
--------------
本入口默认仍是本地验收的 ``X-Demo-User`` 预设审批人，仅允许绑定环回地址本地
验收。需要正式登录/会话/只读/能力诊断的部署使用同仓 ``formal_server.py``
（由 B S1 迁入，使用服务端 accounts、HttpOnly cookie、持久化状态和实际
config 校验）；生产环境必须由宿主可信认证替代演示身份。不得把本入口直接暴露
到非受信网络。

真实恢复复测
------------
默认启用自动恢复复测：未显式传入 ``retest_config`` 时，若存在
``config/retest.wiki.json`` 就装配 B 迁入的 ``RollbackRetestCoordinator`` +
真实指标提供器；显式路径可覆盖，默认配置不存在时撤销只恢复目标并如实返回
``retest_state=NOT_CONFIGURED``。基线版本由配置中不可变的
``baseline_version``（初始检索配置摘要）锁定；``current_version`` 指向 A 的
真实检索配置对象，每次读取当前摘要，因此撤销恢复后与 ``before_version``
一致。构建服务与启动恢复不访问指标服务；只有真实撤销（或显式手动复测）
才向指标服务提交任务。配置缺失或目标漂移必须阻断并审计，不得伪造 APPLIED。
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
from openkb_eval.evolve.formal_assembly import (  # noqa: E402
    build_formal_router,
    build_live_runner,
    ensure_runtime_catalog,
    resolve_runtime_binding,
)
from openkb_eval.version import VERSION  # noqa: E402

WEB = ROOT / "web"
WIKI_CONFIG = ROOT / "data" / "wiki_e2e" / "agent.wiki.yaml"
DEFAULT_CONFIG = WIKI_CONFIG if WIKI_CONFIG.is_file() else ROOT / "config" / "agent.yaml"
CONFIG = DEFAULT_CONFIG
CALIBRATION = ROOT / "results" / "_serve_calibration.json"
RETRIEVAL_CONFIG = ROOT / "results" / "wiki_retrieval_config.json"
DEFAULT_RETEST_CONFIG = ROOT / "config" / "retest.wiki.json"


def _ensure_calibration() -> None:
    """Initialize the judge calibration state file (idempotent)."""
    import json

    if CALIBRATION.is_file():
        return
    CALIBRATION.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "judge_version": "v1", "prompt_version": "p1",
        "canary_band": {"lower": 0.80, "upper": 1.0}, "iaa_kappa": 0.65,
    }
    CALIBRATION.write_text(
        json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


def _ensure_retrieval_config() -> None:
    """Initialize the retrieval-config target read by openkb_llama/store.py."""
    import json

    target = Path(os.environ.get("OPENKB_RETRIEVAL_CONFIG") or RETRIEVAL_CONFIG)
    if target.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "multi_hop_mode": "single_shot",
        "per_doc_dedup": False,
        "query_decomposition": False,
        "rerank_enabled": False,
        "retrieve_top_k": 5,
    }
    target.write_text(
        json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


def _resolve_retest_config(retest_config: Path | str | None) -> Path | None:
    """Resolve an explicit config, or the default only when it exists.

    ``None`` means "use the shipped default if present"; an explicit path is
    authoritative and fails loudly when missing, never silently falling back.
    """
    if retest_config is None:
        return DEFAULT_RETEST_CONFIG if DEFAULT_RETEST_CONFIG.is_file() else None
    path = Path(retest_config)
    if not path.is_file():
        raise FileNotFoundError(f"真实恢复复测配置不存在：{path}")
    return path


def configure_retest(service: Any, retest_config: Path | str | None = None) -> Any:
    """Attach the B retest coordinator, defaulting to config/retest.wiki.json.

    A missing default keeps the service unconfigured so revoke still restores
    the target and reports ``NOT_CONFIGURED`` honestly.  Building the
    coordinator only creates a client and closures; it performs no request
    against the metric service.
    """
    path = _resolve_retest_config(retest_config)
    if path is None:
        return service
    from openkb_eval.evolve.rollback_retest import build_retest_coordinator

    service._retest_coordinator = build_retest_coordinator(
        service._formal_store, path,
    )
    roster = getattr(service, "_formal_roster", None)
    if roster is not None and hasattr(service._retest_coordinator, "set_gain_authorizers"):
        gain_actor = getattr(service._retest_coordinator, "gain_actor_id", None)
        executor_actor = getattr(service._retest_coordinator, "actor_id", None)

        def _can_drive_gain(actor: str, _source: Any) -> bool:
            return actor in {gain_actor, executor_actor} or roster.role_of(actor) is not None

        service._retest_coordinator.set_gain_authorizers(
            authorize_verification=_can_drive_gain,
            authorize_judgment=_can_drive_gain,
        )
    return service


def recover_on_startup(
    service: Any, *, resume_retests: bool = False,
) -> list[dict[str, Any]]:
    """Idempotent local startup recovery under the same mutation gate as backups.

    Startup only completes local approved-implementation recovery.  The default
    retest provider targets a live metric service, so resuming pending retests
    is opt-in (``resume_retests=True``); building or starting the service never
    calls the metric service on its own.  A real revoke or explicit manual
    retest remains the action that submits work to the metric service.
    """
    from openkb_eval.evolve.runtime_gate import mutation_gate

    database = Path(service.database)
    with mutation_gate(database.parent):
        service.recover_approved()
        if not resume_retests:
            return []
        return service.recover_rollback_retests()


def build_service(
    db: Path,
    proposal_db: Path | None = None,
    *,
    config_path: Path | str | None = None,
    retest_config: Path | str | None = None,
):
    """Build the unified same-database formal management service.

    ``proposal_db`` is accepted only so old callers receive a concrete, early
    migration error.  Mixed proposal stores are intentionally unsupported.
    """
    if proposal_db is not None:
        raise ValueError(
            "已废止 --proposal-db 独立提案库模式：请在统一管理库中经 FormalProposalStore "
            "处理主库原单（本入口使用 FormalManagementService）；不要再混接第二提案库。"
        )
    from formal_server import FormalManagementService

    config = Path(config_path) if config_path is not None else DEFAULT_CONFIG
    settings = load_agent_settings(str(config))
    roster = ApprovalRoster.from_settings(settings)
    _ensure_calibration()
    _ensure_retrieval_config()
    binding = resolve_runtime_binding(
        config, root=ROOT, target_id=settings.services.target or None,
        retrieval_config_path=os.environ.get("OPENKB_RETRIEVAL_CONFIG") or RETRIEVAL_CONFIG,
    )
    runner = build_live_runner(binding)
    router = build_formal_router(binding, calibration_path=CALIBRATION)
    service = FormalManagementService(
        str(db),
        roster=roster,
        router=router,
        evidence_dir=ROOT / "results" / "evidence",
        runner=runner,
        async_diagnostics=True,
    )
    ensure_runtime_catalog(service.connection, root=ROOT, config_path=config)
    return configure_retest(service, retest_config)


def identity(request=None) -> tuple[str, str]:
    """Local-acceptance identity: X-Demo-User header, first approver by default.

    Use formal_server.py for server-side account sessions. Never expose this
    demo identity to an untrusted network.
    """
    settings = load_agent_settings(str(CONFIG))
    roster = ApprovalRoster.from_settings(settings)
    name = request.headers.get("X-Demo-User") if request is not None else None
    if name not in roster.names():
        name = roster.approvers[0].name
    return (name, "operator")


def main() -> int:
    global CONFIG
    parser = argparse.ArgumentParser(description="OpenKB-Eval Web 管理端（A 基线 + B 正式治理栈）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--db", default=str(ROOT / "results" / "mgmt.sqlite"))
    parser.add_argument("--config", default=None, help="目标 profile 配置（默认 data/wiki_e2e/agent.wiki.yaml）")
    parser.add_argument("--proposal-db", default=None, help="已废弃：独立提案库不再支持，传入将拒绝启动")
    parser.add_argument(
        "--retest-config", default=None,
        help="覆盖默认真实恢复复测配置（默认 config/retest.wiki.json；默认不存在则撤销不自动复测）",
    )
    args = parser.parse_args()

    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print("[serve] 拒绝启动：演示身份只允许绑定环回地址；正式部署请使用 formal_server.py --accounts ...", file=sys.stderr)
        return 2
    if args.proposal_db:
        print(
            "[serve] 已废止 --proposal-db：统一使用管理库内 FormalProposalStore，"
            "不能再混接独立提案库；请移除该参数后重启。",
            file=sys.stderr,
        )
        return 2
    selected_config = Path(args.config) if args.config else DEFAULT_CONFIG
    CONFIG = selected_config
    resolved_retest = _resolve_retest_config(args.retest_config)
    service = build_service(
        Path(args.db), None, config_path=selected_config, retest_config=args.retest_config,
    )
    recovered = recover_on_startup(service)
    if recovered:
        print("[serve] 启动恢复结果：" + str(recovered))
    app = create_management_app(service, web_dir=str(WEB), identity=identity)

    import uvicorn

    print(f"[serve] OpenKB-Eval Web 管理端 v{VERSION}")
    print(f"[serve] 前端 + 后端：http://{args.host}:{args.port}/")
    print(f"[serve] 管理库（唯一提案来源）：{args.db}")
    print(f"[serve] 目标配置：{args.config or DEFAULT_CONFIG}")
    print(f"[serve] 恢复复测：{resolved_retest or '(未配置：撤销后不自动复测，如实返回 NOT_CONFIGURED)'}")
    print("[serve] 本地验收身份 X-Demo-User；正式认证/只读部署请用 formal_server.py。")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
