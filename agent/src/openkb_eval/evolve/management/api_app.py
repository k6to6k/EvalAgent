"""变更单管理端 FastAPI 入口（对齐甲方《后端接口对接文档》§10.1 + V05-V08）。

A 侧 Web 管理端主体仍是 Flask（见 ``management/http.py`` 的 ``create_app``）；
本模块提供**变更单接口**的 FastAPI 宿主，把 B 侧 ``evolve/api.py`` 的
``build_change_request_router`` 挂到独立 FastAPI 应用上，与 Flask 管理端的
run/report/assistant 等接口职责分离、互不影响。

用法
----
    from openkb_eval.evolve.evolution_runtime import EvolutionRuntime
    from openkb_eval.evolve.management.api_app import create_change_request_app

    runtime = EvolutionRuntime(
        "run.sqlite",
        approval_role=roster.role_of,          # 审批人名单（ApprovalRoster.role_of）
        rollback=rollback_executor,             # 可信撤销执行端（可选，缺省则 revoke 返回 503）
        metric=metric_provider,                 # 复测 Metric 提供端（可选，缺省则 retest 返回 503）
    )
    app = create_change_request_app(runtime)

    # 直接运行：python -m openkb_eval.evolve.management.api_app <db_path> [--host] [--port]
"""

from __future__ import annotations

from fastapi import FastAPI

from openkb_eval.evolve.api import build_change_request_router, install_change_request_error_handler
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime


def create_change_request_app(runtime: EvolutionRuntime) -> FastAPI:
    """创建承载变更单 6 条接口的 FastAPI 应用（``/api/v1/change-requests/*``）。"""
    app = FastAPI(title="OpenKB-Eval 变更单管理端", version="1.0")
    install_change_request_error_handler(app)
    app.include_router(build_change_request_router(runtime))
    return app


def main() -> None:
    """``python -m ...api_app <db_path>`` 便捷启动；正式部署由宿主装配 ``EvolutionRuntime``。"""
    import argparse

    from openkb_eval.core.agent_settings import AgentSettings
    from openkb_eval.evolve.approval_guard import ApprovalRoster

    parser = argparse.ArgumentParser(description="变更单 FastAPI 管理端")
    parser.add_argument("db_path", help="SQLite 数据库路径（提案库）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()

    try:
        settings = AgentSettings()
        roster = ApprovalRoster.from_settings(settings)
    except Exception:
        roster = None

    runtime = EvolutionRuntime(
        args.db_path,
        approval_role=roster.role_of if roster is not None else None,
    )
    app = create_change_request_app(runtime)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
