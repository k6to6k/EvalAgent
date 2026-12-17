"""受保护的管理服务。只在本机监听，使用服务端账号映射。"""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import uvicorn
from change_requests import Approval, Changes, Reason
from demo_management_api import (
    MAX_BODY_BYTES,
    PREFIX,
    ApiError,
    DemoHandler,
    DemoTasks,
    Download,
    invalid,
)
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import ResourceCatalog
from openkb_eval.security import Accounts


def error(status, code, message, details=None):
    return JSONResponse(
        {
            "error": dict(
                code=code, message=message, details=details or [], request_id="req_" + uuid4().hex
            )
        },
        status_code=status,
    )


def configure_contract(schema):
    """Describe the protected service, including middleware errors and change requests."""
    paths = schema["paths"]
    components = schema["components"]["schemas"]
    components["ChangeRequest"] = {
        "type": "object",
        "required": [
            "id",
            "cycle_id",
            "status",
            "approvals",
            "review_requirement",
            "allowed_actions",
            "verification",
        ],
        "properties": {
            **{
                k: {"type": "string"}
                for k in ("id", "cycle_id", "status", "title", "type", "reason", "tested_system")
            },
            **{
                k: {"type": "array", "items": {"type": "object"}}
                for k in ("approvals", "history", "evidence")
            },
            "review_requirement": {
                "type": "object",
                "required": ["required_count", "completed_count", "remaining_count", "description"],
            },
            "verification": {"type": ["object", "null"]},
            "allowed_actions": {"type": "array", "items": {"type": "string"}},
            "change": {"type": "object"},
            "proposed_by": {"type": "object"},
            "auto_approval": {"type": "object"},
            "expected_benefit": {"type": ["string", "object"]},
            "rollback_plan": {"type": ["string", "object"]},
        },
    }
    ref = {"$ref": "#/components/schemas/ChangeRequest"}
    for path, methods in paths.items():
        for verb, op in methods.items():
            if verb not in ("get", "post", "delete"):
                continue
            responses = op["responses"]
            codes = {400, 401, 403, 404, 500}
            if "/change-requests/" in path:
                codes.update([409, 503])
                responses.pop("422", None)
                reply = ref
                if path.endswith("/list"):
                    op["parameters"] = [
                        {
                            "in": "query",
                            "name": key,
                            "schema": {"type": "integer" if key == "limit" else "string"},
                        }
                        for key in ("tested_system", "cycle_id", "status", "cursor", "limit")
                    ]
                    reply = {
                        "type": "object",
                        "properties": {
                            "items": {"type": "array", "items": ref},
                            "has_more": {"type": "boolean"},
                            "next_cursor": {"type": ["string", "null"]},
                        },
                    }
                elif path.endswith(("/approve", "/reject")):
                    reply = {
                        "type": "object",
                        "properties": {
                            "change_request": ref,
                            "decision_recorded": {"type": "boolean"},
                        },
                    }
                responses["200"]["content"]["application/json"]["schema"] = reply
            if path.endswith("/download"):
                codes.add(410)
            if "/jobs/" in path:
                codes.add(503)
                responses["200"]["content"]["application/json"]["schema"]["anyOf"].append(
                    {
                        "type": "object",
                        "required": ["job_id", "status", "result", "error", "progress"],
                        "properties": {
                            "job_id": {"type": "string"},
                            "status": {"type": "string"},
                            "progress": {"type": ["number", "null"]},
                            "result": {"type": ["object", "null"]},
                            "error": {"type": ["object", "null"]},
                        },
                    }
                )
            if path.endswith("/reports/{report_id}/detail"):
                codes.add(503)
                op.setdefault("parameters", []).append(
                    {
                        "in": "query",
                        "name": "evidence_id",
                        "description": "仅限当前 R1–R5 报告引用的脱敏记录，返回 selected_evidence",
                        "schema": {"type": "string"},
                    }
                )
            for code in sorted(codes):
                responses.setdefault(
                    str(code),
                    {
                        "description": {401: "未认证", 403: "权限不足", 410: "下载已过期"}.get(
                            code, "请求未完成"
                        ),
                        "content": {
                            "application/json": {"schema": {"$ref": "#/components/schemas/Error"}}
                        },
                    },
                )


def load_connector(spec, methods):
    from importlib import import_module

    module, attr = spec.split(":", 1)
    connector = getattr(import_module(module), attr)()
    if not all(callable(getattr(connector, name, None)) for name in methods):
        raise ValueError("连接器缺少约定方法")
    return connector


def create_app(tasks, accounts: Accounts, changes: Changes, origin=None, *, channels=None):
    app = FastAPI(title="OpenKB-Eval Management", docs_url=None, redoc_url=None)
    server = SimpleNamespace(tasks=tasks, frontend_origin=origin, async_exports=True)
    if channels is not None:
        server.report_dispatch = channels.dispatch
        server.notification_status = getattr(channels, "status", None)
        server.review_status = getattr(channels, "review_status", None)
    app.state.server = server
    app.state.changes = changes

    @app.exception_handler(ApiError)
    async def api_error(request, exc):
        return error(exc.status, exc.code, str(exc), exc.details)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return error(exc.status_code, "HTTP_ERROR", "路径或请求方法不受支持")

    @app.exception_handler(RequestValidationError)
    async def bad(request, exc):
        return error(
            400,
            "VALIDATION_ERROR",
            "请求参数不合法",
            [{"field": str(e["loc"][-1]), "reason": e["type"]} for e in exc.errors()],
        )

    @app.middleware("http")
    async def authorize(request, call_next):
        if request.headers.get("origin") and request.headers["origin"] != origin:
            return error(403, "ORIGIN_NOT_ALLOWED", "前端来源未配置")
        headers = request.headers.getlist("authorization")
        actor = accounts.identify(headers[0]) if len(headers) == 1 else None
        if not actor:
            return error(401, "UNAUTHENTICATED", "缺少有效访问凭据")
        request.state.actor = actor
        path = request.url.path
        if request.method != "GET":
            role = (
                "reviewer"
                if path.startswith(PREFIX + "/change-requests/")
                and path.endswith(("/approve", "/reject"))
                else "operator"
            )
            if not actor.allows(role):
                return error(403, "FORBIDDEN", "无操作权限")
        if (
            "evidence_id" in request.query_params or path.endswith("/download")
        ) and not actor.allows("operator"):
            return error(403, "FORBIDDEN", "无下载权限")
        if (
            path.startswith(PREFIX + "/change-requests/")
            and not path.endswith("/list")
            and request.query_params
        ):
            return error(400, "VALIDATION_ERROR", "变更单操作不接受查询参数")
        if len(request.query_params) != len(request.query_params.multi_items()):
            return error(400, "VALIDATION_ERROR", "查询参数重复")
        if (
            request.headers.get("transfer-encoding")
            or not request.headers.get("content-length", "0").isdigit()
            or int(request.headers.get("content-length", "0")) > MAX_BODY_BYTES
        ):
            return error(400, "VALIDATION_ERROR", "请使用固定长度且不超过8 KiB的请求体")
        try:
            return await call_next(request)
        except Exception:
            return error(500, "INTERNAL_ERROR", "服务处理失败")

    if origin:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[origin],
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
        )

    base = PREFIX + "/change-requests"

    @app.get(base + "/list")
    def listing(request: Request):
        params = dict(request.query_params)
        if set(params) - {"limit", "cursor", "tested_system", "cycle_id", "status"}:
            raise invalid("query", "不支持的筛选参数")
        return changes.listing(params, request.state.actor)

    @app.get(base + "/{change_id}/detail")
    def detail(change_id: str, request: Request):
        return changes.get(change_id, request.state.actor)

    @app.post(base + "/{change_id}/approve")
    def approve(change_id: str, request: Request, body: Approval):
        return changes.decide(change_id, request.state.actor, "approve", body.comment)

    @app.post(base + "/{change_id}/reject")
    def reject(change_id: str, request: Request, body: Reason):
        return changes.decide(change_id, request.state.actor, "reject", body.reason)

    @app.post(base + "/{change_id}/revoke")
    def revoke(change_id: str, request: Request, body: Reason):
        return changes.execute(change_id, request.state.actor, "revoke", body.reason)

    @app.post(base + "/{change_id}/retest")
    def retest(change_id: str, request: Request, body: Reason):
        return changes.execute(change_id, request.state.actor, "retest", body.reason)

    async def dispatch(request: Request):
        headers = Message()
        for k, v in request.headers.items():
            headers[k] = v
        path = request.url.path + ("?" + request.url.query if request.url.query else "")
        if request.headers.get("Idempotency-Key", "").startswith("change:"):
            raise invalid("Idempotency-Key", "保留请求键")
        h = SimpleNamespace(
            headers=headers,
            command=request.method,
            path=path,
            server=server,
            rfile=BytesIO(await request.body()),
            actor_id=request.state.actor.id,
        )
        h.read_json = lambda: DemoHandler.read_json(h)
        status, payload = await run_in_threadpool(DemoHandler.route, h)
        if isinstance(payload, Download):
            return Response(
                payload.content,
                status,
                headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''"
                    + quote(payload.filename, safe="")
                },
                media_type=payload.content_type,
            )
        return JSONResponse(payload, status)

    spec = json.loads(
        (Path(__file__).resolve().parents[1] / "docs/评测后端接口/openapi.json").read_text(
            encoding="utf-8-sig"
        )
    )
    for path, operations in spec["paths"].items():
        app.add_api_route(
            PREFIX + path,
            dispatch,
            methods=[m.upper() for m in operations if m in ("get", "post", "delete")],
            include_in_schema=False,
        )
    schema = app.openapi()
    schema["paths"].update({PREFIX + k: v for k, v in spec["paths"].items()})
    for group, values in spec["components"].items():
        schema["components"].setdefault(group, {}).update(values)
    schema["components"].setdefault("securitySchemes", {})["Bearer"] = {
        "type": "http",
        "scheme": "bearer",
    }
    schema["security"] = [{"Bearer": []}]
    configure_contract(schema)
    return app


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--accounts", type=Path, required=True)
    p.add_argument("--store", type=Path, default=Path("runs/secure.sqlite3"))
    p.add_argument("--shared", help="启用独立 v1.3 共用数据库")
    p.add_argument("--origin")
    p.add_argument("--port", type=int, default=8765)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--resources")
    mode.add_argument("--synthetic", action="store_true")
    p.add_argument(
        "--connector", help="可信本地模块 module:factory；返回含 rollback 和 sync 方法的对象"
    )
    p.add_argument(
        "--report-connector",
        help="可信本地报告渠道 module:factory，提供 dispatch、status、review_status",
    )
    p.add_argument(
        "--auto-top-k", action="store_true", help="仅在已授权低风险规则后开启，默认须人工审批"
    )
    args = p.parse_args()
    if args.shared and args.synthetic:
        p.error("合成服务不得向共用库写入，请使用独立测试库")
    accounts = Accounts(json.loads(args.accounts.read_text(encoding="utf-8-sig")))
    resources = ResourceCatalog.from_manifest(args.resources) if args.resources else None
    connector = load_connector(args.connector, ("sync", "rollback")) if args.connector else None
    channels = (
        load_connector(args.report_connector, ("dispatch",)) if args.report_connector else None
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        tasks = DemoTasks(pool, ResultStore(args.store, shared_db=args.shared), resources=resources)
        try:
            changes = Changes(
                args.store.with_suffix(".changes.db"),
                tasks,
                connector.rollback if connector else None,
                auto_top_k=args.auto_top_k,
            )
            if connector:
                connector.sync(changes)
            uvicorn.run(
                create_app(tasks, accounts, changes, args.origin, channels=channels),
                host="127.0.0.1",
                port=args.port,
                access_log=False,
            )
        finally:
            tasks.close()
