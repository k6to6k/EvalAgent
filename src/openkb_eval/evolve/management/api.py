"""Web 管理端 FastAPI 路由层（智能体方 27 个接口）。

对齐甲方《OpenKB-Eval_Web管理端接口设计说明书 v1.0》§2（前缀、包络、请求头）、
§6/§10/§11/§4（接口路径），复用 ``management/common.py`` 的协议层与
``management/service.py`` 的业务层。

本模块取代 ``management/http.py``（Flask 蓝图，已废弃）作为唯一对外路由层；
每个端点只做「解析参数 → 调 ``ManagementService`` → 用 ``common`` 的包络返回」，
不承载业务逻辑。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from openkb_eval.evolve.management.common import (
    VALID_ROLES,
    ApiError,
    RequestMeta,
    Response,
    envelope,
    request_meta,
)
from openkb_eval.evolve.management.service import ManagementService


def _make_request_meta(
    identity: Callable[..., tuple[str, str] | None] | None,
) -> Callable[[Request], RequestMeta]:
    """构造 FastAPI 依赖：从请求头 + 宿主身份回调构造 ``RequestMeta``。

    对齐 Flask 版 ``http.py`` 的 ``dispatch`` 逻辑：
    1. 先用协议层 ``request_meta`` 解析请求头（角色、请求号、幂等键、工作区）；
    2. 若宿主提供了 ``identity``，调用它拿「已认证身份」，校验后写入
       ``meta.user`` / ``meta.role``（防客户端冒充审批人）。

    ``identity`` 可声明为无参（``lambda: (name, role)``）或接收 ``Request``
    （``lambda request: ...``，便于按请求头切换身份）。此处按参数个数自动适配。
    """

    def _request_meta(request: Request) -> RequestMeta:
        # FastAPI 的 Headers 是大小写不敏感的多值映射，转成普通 dict 传给协议层。
        meta = request_meta({key: value for key, value in request.headers.items()})
        if identity is not None:
            verified = _invoke_identity(identity, request)
            if verified is not None:
                actor, role = verified
                if not isinstance(actor, str) or not actor.strip() or role not in VALID_ROLES:
                    raise ApiError(1003, "认证身份无效")
                meta.user = actor.strip()
                meta.role = role
        return meta

    return _request_meta


def _invoke_identity(
    identity: Callable[..., tuple[str, str] | None], request: Request,
) -> tuple[str, str] | None:
    """按回调签名调用 ``identity``：接受 ``Request`` 时传请求，否则无参调用。"""
    try:
        sig = inspect.signature(identity)
    except (TypeError, ValueError):
        # 内建/无法反射的回调（如 functools.partial）按无参调用兜底。
        return identity()
    positional = [
        p for p in sig.parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    if any(p.kind is p.VAR_POSITIONAL for p in sig.parameters.values()):
        return identity(request)
    return identity(request) if positional else identity()


def _to_response(result: Response) -> JSONResponse:
    """把协议层 ``Response``（body + http_status）转成 FastAPI JSONResponse。

    ``Response.body`` 已是 ``{code,message,data,request_id}`` 包络（由 ``common.envelope``
    生成），此处只负责按 ``http_status`` 落成 HTTP 响应；并像 Flask 版 ``_to_flask`` 一样
    把 ``request_id`` 回显到 ``X-Request-Id`` 响应头。
    """
    response = JSONResponse(status_code=result.http_status, content=result.body)
    response.headers["X-Request-Id"] = result.body.get("request_id", "")
    return response


def _raise_api_error(error: ApiError, meta: RequestMeta) -> None:
    """把业务错误包装为 FastAPI 异常（由应用层异常处理器统一格式化）。

    保留 ``meta.request_id`` 以便错误包络回显请求号。
    """
    raise ApiError(
        error.code,
        error.message,
        data=error.data,
        http_status=error.http_status,
    ) from error


def install_error_handler(app) -> None:
    """在 FastAPI 应用上注册 ``ApiError`` 异常处理器，统一输出甲方错误包络。

    Flask 版 ``http.py`` 的 ``_error()`` 手动 try/except 捕获 ``ApiError`` 并
    ``jsonify``；FastAPI 版改为注册异常处理器，路由函数里无需手动捕获。
    """

    @app.exception_handler(ApiError)
    async def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        # 注意：这里解析请求头只是为了回显 request_id；若请求头本身非法（例如 X-Role
        # 取值错误导致当前这个 ApiError），`request_meta` 会再次抛错，形成递归。
        # 因此用 try/except 兜底：解析失败就退化为不带 request_id 的包络。
        try:
            meta = _make_request_meta(None)(request)
            request_id = meta.request_id
        except ApiError:
            request_id = None
        body = envelope(
            exc.data,
            code=exc.code,
            message=exc.message,
            request_id=request_id,
        )
        response = JSONResponse(status_code=exc.http_status, content=body)
        response.headers["X-Request-Id"] = request_id or ""
        return response

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(
        request: Request, exc: StarletteHTTPException,
    ) -> JSONResponse:
        # 对齐 Flask 版 http.py 的 404/405 errorhandler：未知接口 → 2001，方法不允许 → 1002。
        # 其余 Starlette HTTPException（如 422 等）不属于管理端契约，原样透传。
        if exc.status_code == 404:
            error = ApiError(2001, "接口不存在")
        elif exc.status_code == 405:
            error = ApiError(1002, "请求方法不允许")
        else:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
        try:
            request_id = _make_request_meta(None)(request).request_id
        except ApiError:
            request_id = None
        body = envelope(
            error.data,
            code=error.code,
            message=error.message,
            request_id=request_id,
        )
        response = JSONResponse(status_code=error.http_status, content=body)
        response.headers["X-Request-Id"] = request_id or ""
        return response


def _query(request: Request) -> dict[str, Any]:
    """把查询参数收集成普通 dict，等价于 Flask 版 ``request.args``。

    FastAPI 端点不再逐个声明 ``Query(...)``，而是整体取出交给 ``service`` 方法，
    由 ``common.parse_pagination`` / ``common.parse_query_int`` 等方法统一解析，
    与 Flask 版行为完全一致、且避免逐参数声明遗漏。
    """
    return dict(request.query_params)


def create_router(
    service: ManagementService,
    *,
    prefix: str = "/api/v1",
    identity: Callable[..., tuple[str, str] | None] | None = None,
) -> APIRouter:
    """创建挂载到 ``/api/v1`` 的管理端 FastAPI 路由。

    ``identity`` 应由可信认证中间件提供（例如已验签 token 对应的用户）；
    未配置时第二阶段写接口（审批等）一律拒绝，不读取 ``X-User`` 等客户端自报字段。

    Step 2 已迁 17 个只读接口；Step 3 迁 10 个写接口（runs 写 3 + events ack +
    evolution rollback + change-requests 6）。
    """
    _request_meta = _make_request_meta(identity)
    router = APIRouter(prefix=prefix, tags=["management"])

    # -- /runs（读） -------------------------------------------------------

    @router.get("/runs")
    def list_runs(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.list_runs(_query(request), meta))

    @router.get("/runs/current")
    def current_runs(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.current_runs(_query(request), meta))

    @router.get("/runs/history")
    def history_runs(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.history_runs(_query(request), meta))

    @router.get("/runs/{run_id}")
    def get_run(run_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.get_run(run_id, meta))

    @router.get("/runs/{run_id}/logs")
    def get_run_logs(run_id: str, request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.get_run_logs(run_id, _query(request), meta))

    # -- /events（读） ------------------------------------------------------

    @router.get("/events")
    def list_events(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.list_events(_query(request), meta))

    @router.get("/events/{event_id}")
    def get_event(event_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.get_event(event_id, meta))

    # -- /evolution（读） ---------------------------------------------------

    @router.get("/evolution/loops/current")
    def evolution_current(meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.evolution_current(meta))

    @router.get("/evolution/loops")
    def evolution_loops(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.evolution_loops(_query(request), meta))

    @router.get("/evolution/loops/{loop_id}/detail")
    def evolution_detail(loop_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.evolution_detail(loop_id, meta))

    @router.get("/evolution/archive")
    def evolution_archive(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.evolution_archive(_query(request), meta))

    # -- /reports（读） -----------------------------------------------------

    @router.get("/reports/summary")
    def report_summary(meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.report_summary(meta))

    @router.get("/reports")
    def list_reports(request: Request, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.list_reports(_query(request), meta))

    @router.get("/reports/{report_id}")
    def get_report(report_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.get_report(report_id, meta))

    @router.get("/reports/{report_id}/evidence/{evidence_id}")
    def get_report_evidence(
        report_id: str, evidence_id: str, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.get_report_evidence(report_id, evidence_id, meta))

    # -- /assistant ---------------------------------------------------------

    @router.post("/assistant/copilot/chat")
    def assistant_chat(
        payload: dict[str, Any], request: Request, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        # 评测助手需要宿主认证身份；业务层 assistant_chat 内部已校验 meta.user。
        return _to_response(service.assistant_chat(payload, meta, prefix=prefix.rstrip("/")))

    # -- /runs（写） --------------------------------------------------------

    @router.post("/runs")
    def create_run(payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.create_run(payload, meta))

    @router.post("/runs/{run_id}/pause")
    def pause_run(run_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.pause_run(run_id, meta))

    @router.post("/runs/{run_id}/resume")
    def resume_run(run_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.resume_run(run_id, meta))

    @router.delete("/runs/{run_id}")
    def delete_run(run_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.delete_run(run_id, meta))

    # -- /events（写） -------------------------------------------------------

    @router.post("/events/{event_id}/ack")
    def ack_event(
        event_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.ack_event(event_id, payload, meta))

    # -- /evolution（写） ----------------------------------------------------

    @router.post("/evolution/loops/{loop_id}/rollback")
    def rollback_loop(loop_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.rollback_loop(loop_id, meta))

    # -- /change-requests（6 端点，路径对齐甲方文档，无 /list /detail 后缀） ---

    @router.get("/change-requests")
    def list_change_requests(
        request: Request, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.list_change_requests(_query(request), meta))

    @router.get("/change-requests/{chg_id}")
    def get_change_request(chg_id: str, meta: RequestMeta = Depends(_request_meta)) -> JSONResponse:
        return _to_response(service.get_change_request(chg_id, meta))

    @router.post("/change-requests/{chg_id}/approve")
    def approve_change_request(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.approve_change_request(chg_id, payload, meta))

    @router.post("/change-requests/{chg_id}/reject")
    def reject_change_request(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.reject_change_request(chg_id, payload, meta))

    @router.post("/change-requests/{chg_id}/revoke")
    def revoke_change_request(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.revoke_change_request(chg_id, payload, meta))

    @router.post("/change-requests/{chg_id}/retest")
    def retest_change_request(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.retest_change_request(chg_id, payload, meta))

    @router.post("/change-requests/{chg_id}/verification/start")
    def start_gain_verification(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.start_gain_verification(chg_id, payload or {}, meta))

    @router.post("/change-requests/{chg_id}/verification/advance")
    def advance_gain_observation(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.advance_gain_observation(chg_id, payload or {}, meta))

    @router.post("/change-requests/{chg_id}/verification/verdict")
    def record_gain_verdict(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.record_gain_verdict(chg_id, payload or {}, meta))

    @router.post("/change-requests/{chg_id}/resume")
    def resume_change_request(
        chg_id: str, payload: dict[str, Any], meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.resume_change_request(chg_id, payload or {}, meta))

    # -- /measurements（N1 正式新测量；锁定的真实 Runner） ------------------

    @router.post("/measurements")
    def start_measurement(
        payload: dict[str, Any] | None = None, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.start_measurement(payload or {}, meta))

    @router.get("/measurements")
    def list_measurements(
        request: Request, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.list_measurements(_query(request), meta))

    @router.get("/measurements/{measurement_id}")
    def get_measurement(
        measurement_id: str, meta: RequestMeta = Depends(_request_meta),
    ) -> JSONResponse:
        return _to_response(service.get_measurement(measurement_id, meta))

    return router


__all__ = [
    "ApiError",
    "RequestMeta",
    "Response",
    "create_router",
    "install_error_handler",
    "_make_request_meta",
    "_to_response",
]
