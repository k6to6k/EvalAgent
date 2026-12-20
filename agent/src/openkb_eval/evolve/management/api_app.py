"""Web 管理端 FastAPI 宿主（智能体方 27 个接口的唯一入口）。

对齐甲方《OpenKB-Eval_Web管理端接口设计说明书 v1.0》，取代两套旧实现：
- ``management/http.py``（Flask 蓝图，已废弃）——A 侧 Web 管理端主体；
- ``evolve/api.py``（B 侧变更单 FastAPI 路由，已废弃）——只承载变更单 6 端点。

本模块把 ``management/api.py`` 的 ``create_router``（27 端点）挂到单一 FastAPI
应用上，复用 ``management/service.py`` 的全部业务逻辑。

用法
----
    from openkb_eval.evolve.management.api_app import create_management_app
    from openkb_eval.evolve.management.service import ManagementService

    service = ManagementService("run.sqlite", approval_roster=..., ...)
    app = create_management_app(service, identity=lambda: ("alice", "operator"))

    # 直接运行：python -m openkb_eval.evolve.management.api_app <db_path> [--host] [--port]
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from openkb_eval.evolve.management.api import create_router, install_error_handler
from openkb_eval.evolve.management.service import ManagementService

#: 进化中心前端的默认存放目录（相对本文件定位）。
_DEFAULT_WEB_DIR = Path(__file__).resolve().parent.parent.parent.parent.parent / "web"


def _demo_identity(*_args: object) -> tuple[str, str]:
    """演示用身份注入：固定返回一个已授权审批人。

    正式部署时必须由宿主可信认证中间件替换，否则客户端可冒充审批人。
    """
    return ("alice", "operator")


def create_management_app(
    service: ManagementService,
    *,
    prefix: str = "/api/v1",
    identity: Callable[..., tuple[str, str] | None] | None = None,
    web_dir: str | Path | None = None,
    demo_identity: bool = False,
) -> FastAPI:
    """创建承载全部 27 条接口的 FastAPI 应用（``/api/v1/*``）。

    ``identity`` 由可信认证中间件提供（例如已验签 token 对应的用户），用于
    审批等写接口的身份注入；未配置时写接口按协议层规则拒绝。

    额外支持：
    - ``web_dir``：挂载进化中心前端静态目录到根路径 ``/``（同源访问，避免 CORS）。
    - ``demo_identity``：本地演示时用固定审批人身份，便于前端直接点审批联调。
      生产环境务必置 ``False`` 并由宿主注入真实 ``identity``。
    """
    app = FastAPI(title="OpenKB-Eval Web 管理端", version="1.0")
    install_error_handler(app)

    resolved_identity = identity
    if resolved_identity is None and demo_identity:
        resolved_identity = _demo_identity

    app.include_router(create_router(service, prefix=prefix, identity=resolved_identity))

    # 挂载前端（默认 web 目录；显式传 None 且目录不存在时跳过）。
    web = Path(web_dir) if web_dir is not None else _DEFAULT_WEB_DIR
    if web.is_dir() and (web / "evolution.html").is_file():
        app.mount("/static", StaticFiles(directory=str(web)), name="web-static")

        @app.get("/", include_in_schema=False)
        def _index() -> RedirectResponse:
            return RedirectResponse(url="/static/evolution.html")

    return app


def main() -> None:
    """``python -m ...api_app <db_path>`` 便捷启动；正式部署由宿主装配 ``ManagementService``。"""
    import argparse

    parser = argparse.ArgumentParser(description="Web 管理端 FastAPI 服务")
    parser.add_argument("db_path", help="SQLite 数据库路径（管理端库）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--web-dir", default=None, help="前端静态目录（默认自动定位到 agent/web）")
    parser.add_argument("--demo-identity", action="store_true", help="本地演示：注入固定审批人身份")
    # 可选：接入真实撤销执行端（缺省时撤销/复测接口返回 503 待宿主注入）。
    parser.add_argument("--proposal-db", default=None, help="真实运行提案库路径（EvolutionRuntime 依赖）")
    parser.add_argument("--target-id", default=None, help="被测系统标识（system_code），阈值执行器据此定位目标线")
    parser.add_argument("--metric-target-db", default=None, help="阈值执行器共享库 SQLite 路径（含 metric_target 表）")
    parser.add_argument("--redteam-dir", default=None, help="红队库执行器数据集目录（含 cases.jsonl）")
    parser.add_argument("--calibration", default=None, help="裁判校准执行器 JSON 路径")
    args = parser.parse_args()

    rollback_dispatcher = None
    if args.proposal_db:
        from openkb_eval.evolve.change_executor_router import (
            build_change_executor_router, rollback_dispatcher_for,
        )
        from openkb_eval.evolve.evolution_runtime import EvolutionRuntime

        router = build_change_executor_router(
            target_id=args.target_id or "",
            metric_target_db=args.metric_target_db,
            redteam_dir=args.redteam_dir,
            calibration_path=args.calibration,
        )
        runtime = EvolutionRuntime(args.proposal_db, config_executor=router)
        rollback_dispatcher = rollback_dispatcher_for(runtime)

    # 命令行便捷入口只装配最小服务；审批名单、回滚执行端等由正式宿主注入。
    service = ManagementService(
        args.db_path,
        proposal_db=args.proposal_db or None,
        rollback_dispatcher=rollback_dispatcher,
    )
    app = create_management_app(service, demo_identity=args.demo_identity)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
