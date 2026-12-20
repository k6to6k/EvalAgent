""".. deprecated:: 方案A

Web 管理端第一阶段 HTTP 适配层（Flask 蓝图）——**已废弃**。

依据：《OpenKB-Eval_Web管理端接口设计说明书.md》§2（前缀、包络、请求头）
及 §6/§10/§11/§4（接口路径）。

本模块已被 ``management/api.py``（FastAPI 路由层）取代，作为唯一对外路由层；
请改用 ``management/api_app.py`` 的 ``create_management_app``。本文件仅保留作
历史对照，不再维护、不再作为对外入口。
"""

from __future__ import annotations

from collections.abc import Callable

from flask import Flask, Blueprint, Response as FlaskResponse, jsonify, request

from openkb_eval.evolve.management.common import (
    ApiError,
    RequestMeta,
    Response,
    VALID_ROLES,
    envelope,
    request_meta,
)
from openkb_eval.evolve.management.service import ManagementService


def _to_flask(result: Response, meta: RequestMeta) -> FlaskResponse:
    response = jsonify(result.body)
    response.status_code = result.http_status
    response.headers["X-Request-Id"] = meta.request_id
    return response


def _error(error: ApiError, meta: RequestMeta) -> FlaskResponse:
    body = envelope(
        error.data, code=error.code, message=error.message, request_id=meta.request_id,
    )
    response = jsonify(body)
    response.status_code = error.http_status
    response.headers["X-Request-Id"] = meta.request_id
    return response


def create_blueprint(
    service: ManagementService,
    *,
    prefix: str = "/api/v1",
    identity: Callable[[], tuple[str, str] | None] | None = None,
) -> Blueprint:
    """创建挂载到 ``/api/v1`` 的管理端蓝图；只有宿主身份回调可以提供审批身份。

    ``identity`` 应由可信认证中间件提供（例如已验签的 token 对应的用户）。
    未配置时第二阶段写接口一律拒绝，不读取 ``X-User`` 等客户端自报字段。
    """
    bp = Blueprint("openkb_eval_management", __name__, url_prefix=prefix)

    def dispatch(handler) -> FlaskResponse:
        meta = RequestMeta()
        try:
            meta = request_meta(request.headers)
            if identity is not None:
                verified = identity()
                if verified is not None:
                    actor, role = verified
                    if not isinstance(actor, str) or not actor.strip() or role not in VALID_ROLES:
                        raise ApiError(1003, "认证身份无效")
                    meta.user = actor.strip()
                    meta.role = role
            result = handler(meta)
        except ApiError as error:
            return _error(error, meta)
        except Exception as exc:  # noqa: BLE001 - 未知异常统一 5000，不泄露堆栈
            error = ApiError(5000, f"内部错误：{type(exc).__name__}")
            return _error(error, meta)
        return _to_flask(result, meta)

    def body() -> object:
        return request.get_json(silent=True)

    # -- /runs ------------------------------------------------------------

    @bp.post("/runs")
    def create_run() -> FlaskResponse:
        return dispatch(lambda meta: service.create_run(body(), meta))

    @bp.get("/runs")
    def list_runs() -> FlaskResponse:
        return dispatch(lambda meta: service.list_runs(request.args, meta))

    @bp.get("/runs/current")
    def current_runs() -> FlaskResponse:
        return dispatch(lambda meta: service.current_runs(request.args, meta))

    @bp.get("/runs/history")
    def history_runs() -> FlaskResponse:
        return dispatch(lambda meta: service.history_runs(request.args, meta))

    @bp.get("/runs/<run_id>")
    def get_run(run_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_run(run_id, meta))

    @bp.get("/runs/<run_id>/logs")
    def get_run_logs(run_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_run_logs(run_id, request.args, meta))

    @bp.post("/runs/<run_id>/pause")
    def pause_run(run_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.pause_run(run_id, meta))

    @bp.post("/runs/<run_id>/resume")
    def resume_run(run_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.resume_run(run_id, meta))

    @bp.delete("/runs/<run_id>")
    def delete_run(run_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.delete_run(run_id, meta))

    # -- /events ----------------------------------------------------------

    @bp.get("/events")
    def list_events() -> FlaskResponse:
        return dispatch(lambda meta: service.list_events(request.args, meta))

    @bp.get("/events/<event_id>")
    def get_event(event_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_event(event_id, meta))

    @bp.post("/events/<event_id>/ack")
    def ack_event(event_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.ack_event(event_id, body(), meta))

    # -- /change-requests --------------------------------------------------

    @bp.get("/change-requests")
    def list_change_requests() -> FlaskResponse:
        return dispatch(lambda meta: service.list_change_requests(request.args, meta))

    @bp.get("/change-requests/<chg_id>")
    def get_change_request(chg_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_change_request(chg_id, meta))

    @bp.post("/change-requests/<chg_id>/approve")
    def approve_change_request(chg_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.approve_change_request(chg_id, body(), meta))

    @bp.post("/change-requests/<chg_id>/reject")
    def reject_change_request(chg_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.reject_change_request(chg_id, body(), meta))

    @bp.post("/change-requests/<chg_id>/revoke")
    def revoke_change_request(chg_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.revoke_change_request(chg_id, body(), meta))

    @bp.post("/change-requests/<chg_id>/retest")
    def retest_change_request(chg_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.retest_change_request(chg_id, body(), meta))

    # -- /reports ----------------------------------------------------------

    @bp.get("/reports/summary")
    def report_summary() -> FlaskResponse:
        return dispatch(lambda meta: service.report_summary(meta))

    @bp.get("/reports")
    def list_reports() -> FlaskResponse:
        return dispatch(lambda meta: service.list_reports(request.args, meta))

    @bp.get("/reports/<report_id>")
    def get_report(report_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_report(report_id, meta))

    @bp.get("/reports/<report_id>/evidence/<evidence_id>")
    def get_report_evidence(report_id: str, evidence_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.get_report_evidence(report_id, evidence_id, meta))

    # -- /assistant --------------------------------------------------------

    @bp.post("/assistant/copilot/chat")
    def assistant_chat() -> FlaskResponse:
        return dispatch(lambda meta: service.assistant_chat(body(), meta, prefix=prefix.rstrip("/")))

    # -- /evolution -------------------------------------------------------

    @bp.post("/evolution/loops/<loop_id>/rollback")
    def rollback_loop(loop_id: str) -> FlaskResponse:
        return dispatch(lambda meta: service.rollback_loop(loop_id, meta))

    @bp.get("/evolution/loops/current")
    def evolution_current() -> FlaskResponse:
        return dispatch(lambda meta: service.evolution_current(meta))

    @bp.get("/evolution/loops")
    def evolution_loops() -> FlaskResponse:
        return dispatch(lambda meta: service.evolution_loops(request.args, meta))

    @bp.get("/evolution/archive")
    def evolution_archive() -> FlaskResponse:
        return dispatch(lambda meta: service.evolution_archive(request.args, meta))

    # 蓝图内未匹配的路径无法被蓝图 errorhandler 捕获，统一在应用层注册；
    # 这里保留子路径回退处理（挂在同一蓝图下的未知接口）。
    @bp.errorhandler(404)
    def _not_found(_error_obj: Exception) -> FlaskResponse:
        meta = request_meta(request.headers)
        return _error(ApiError(2001, "接口不存在"), meta)

    @bp.errorhandler(405)
    def _method_not_allowed(_error_obj: Exception) -> FlaskResponse:
        meta = request_meta(request.headers)
        return _error(ApiError(1002, "请求方法不允许"), meta)

    return bp


def _install_error_handlers(app: Flask) -> None:
    @app.errorhandler(404)
    def _not_found(_error_obj: Exception) -> FlaskResponse:
        meta = request_meta(request.headers)
        return _error(ApiError(2001, "接口不存在"), meta)

    @app.errorhandler(405)
    def _method_not_allowed(_error_obj: Exception) -> FlaskResponse:
        meta = request_meta(request.headers)
        return _error(ApiError(1002, "请求方法不允许"), meta)


def create_app(
    service: ManagementService,
    *,
    prefix: str = "/api/v1",
    identity: Callable[[], tuple[str, str] | None] | None = None,
) -> Flask:
    """创建可独立运行/挂载的管理端 Flask 应用。"""
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.register_blueprint(create_blueprint(service, prefix=prefix, identity=identity))
    _install_error_handlers(app)
    return app


__all__ = ["create_app", "create_blueprint"]
