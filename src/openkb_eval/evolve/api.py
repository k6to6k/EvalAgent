""".. deprecated:: 方案A

管理端 change-requests HTTP 接口（对齐 management_openapi.json 契约）——**已废弃**。

端点与请求/响应按对接包 `management_openapi.json` 的 `/api/v1/change-requests/*` 冻结：
approve / reject / retest / revoke / detail / list。鉴权与授权由宿主注入（见
``build_change_request_router`` 的 ``actor_header``），本模块只把已认证的 actor_id
传给 B 侧生命周期服务，并把 ``ProposalLifecycleError`` 映射为标准 HTTP 状态码。

本模块已被 ``management/api.py``（FastAPI 路由层）取代：变更单 6 端点统一走
``management/service.py`` 的 ``list/get/approve/reject/revoke/retest_change_request``，
路径对齐甲方文档（无 ``/list`` / ``/detail`` 后缀）。本文件仅保留作历史对照，
不再维护、不再作为对外入口。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NoReturn
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from openkb_eval.agent_core.models import ProposalStatus, ProposalType, RiskLevel, RollbackStatus
from openkb_eval.evolve.evolution_runtime import EvolutionRuntime
from openkb_eval.evolve.proposal_lifecycle import ApprovalDecision, ProposalLifecycleError
from openkb_eval.evolve.proposal_store import ProposalRecord
from openkb_eval.evolve.risk_policy import evaluate, restore_snapshot
from openkb_eval.evolve.verification_summary import verification_summary as _verification_summary


class ChangeRequestApiError(Exception):
    """管理端接口统一错误：由宿主注册异常处理器格式化为 ``{"error": {...}}``。"""

    def __init__(
        self, status_code: int, code: str, message: str, *, details: object = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def install_change_request_error_handler(app) -> None:
    """把 :class:`ChangeRequestApiError` 与参数校验错误统一格式化为甲方错误体。"""

    from fastapi.exception_handlers import request_validation_exception_handler
    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(ChangeRequestApiError)
    async def _handler(request: Request, exc: ChangeRequestApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(exc.code, exc.message, details=exc.details),
        )

    # 保存宿主原有处理器，避免覆盖其他业务接口的校验错误行为
    host_validation_handler = app.exception_handlers.get(RequestValidationError)

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 仅对变更单路径生效；其他路径交回宿主原处理器（或 FastAPI 默认）
        if request.url.path.startswith("/api/v1/change-requests"):
            details = [
                {"field": str(err["loc"][-1]) if err.get("loc") else "", "reason": err.get("msg", "")}
                for err in exc.errors()
            ]
            return JSONResponse(
                status_code=400,
                content=_error_body("VALIDATION_ERROR", "请求参数不合法", details=details),
            )
        handler = host_validation_handler or request_validation_exception_handler
        return await handler(request, exc)


class _Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comment: str = Field(default="", max_length=2000)


class _Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=2000)


def _new_request_id() -> str:
    return "req_" + uuid4().hex


def _error_body(
    code: str, message: str, *, request_id: str | None = None, details: object = None,
) -> dict[str, object]:
    """甲方管理端统一错误体：``{"error": {code, message, request_id, details}}``。"""
    return {
        "error": {
            "code": code,
            "message": message,
            "request_id": request_id or _new_request_id(),
            "details": details if details is not None else [],
        }
    }


def _error_status(code: str) -> int:
    if code in {"PROPOSAL_NOT_FOUND", "VERIFICATION_REQUEST_NOT_FOUND", "ROLLBACK_REQUEST_NOT_FOUND"}:
        return 404
    if "FORBIDDEN" in code:
        return 403
    if "CONFLICT" in code or "STATE" in code or "IN_PROGRESS" in code or "ALREADY" in code:
        return 409
    if "UNAVAILABLE" in code:
        return 503
    return 400


def _http_error(exc: ProposalLifecycleError) -> NoReturn:
    raise ChangeRequestApiError(_error_status(exc.error_code), exc.error_code, str(exc))


def _api_status(record: ProposalRecord) -> str:
    """B 侧 ProposalStatus → 标准库 change_request.status 口径。"""
    return record.standard_status


def _to_change_request(record: ProposalRecord, *, required_signatures: int = 1) -> dict[str, object]:
    """ProposalRecord → OpenAPI ``ChangeRequest``。"""
    submission = record.submission
    proposal = submission.proposal
    approvals = [
        {
            "actor": event.actor,
            "role": (event.detail or {}).get("role"),
            "decision": (event.detail or {}).get("decision"),
            "reason": (event.detail or {}).get("reason"),
            "occurred_at": event.occurred_at.isoformat(),
        }
        for event in record.history
        if event.event_type == "APPROVAL"
    ]
    history = [
        {
            "event_ref": event.event_ref,
            "event_type": event.event_type,
            "actor": event.actor,
            "prior_status": event.prior_status,
            "resulting_status": event.resulting_status,
            "occurred_at": event.occurred_at.isoformat(),
        }
        for event in record.history
    ]
    if record.risk_snapshot is not None:
        evaluation = restore_snapshot(record.risk_snapshot)
    else:
        evaluation = evaluate(proposal)
    required = max(required_signatures, evaluation.required_signatures)
    completed = sum(1 for item in approvals if item["decision"] == "APPROVE")
    api_status = _api_status(record)
    allowed = {
        ProposalStatus.PENDING: ["approve", "reject"],
        ProposalStatus.APPROVED: [],
        ProposalStatus.APPLIED: ["revoke"],
        ProposalStatus.VERIFYING: ["retest", "revoke"],
        ProposalStatus.CONFIRMED: ["revoke"],
        ProposalStatus.EXPIRED: ["revoke"],
    }.get(record.status, [])
    if record.rollback_status is RollbackStatus.SUCCEEDED:
        # 回滚成功：不能再撤销，但可补发/查询复测（重复请求复用原任务）
        allowed = ["retest"]
    elif record.rollback_status is RollbackStatus.IN_PROGRESS:
        # 回滚执行中：禁止重复撤销
        allowed = [action for action in allowed if action != "revoke"]
    result: dict[str, object] = {
        "id": record.proposal_ref,
        "cycle_id": submission.run_id,
        "status": api_status,
        "title": proposal.proposal_id,
        "type": proposal.proposal_type.value,
        "reason": proposal.rationale,
        "tested_system": submission.target_id,
        "approvals": approvals,
        "history": history,
        "evidence": [{"evidence_id": evidence_id} for evidence_id in proposal.evidence_chain],
        "review_requirement": {
            "required_count": required,
            "completed_count": completed,
            "remaining_count": max(required - completed, 0),
            "description": (
                "高风险提案需两名不同角色会签" if required >= 2 else "需一名审批人批准"
            ),
            "risk_level": evaluation.effective.value,
            "policy_version": evaluation.policy_version,
            "matched_rule": evaluation.matched_rule,
        },
        "verification": _verification_summary(record),
        "allowed_actions": allowed,
        "change": proposal.change_content.model_dump(mode="json") if proposal.change_content else None,
        "expected_benefit": proposal.expected_gain,
        "rollback_plan": proposal.rollback_plan,
        "proposed_by": {"actor": proposal.proposer},
    }
    # 自动批准仅在发生时返回对象（甲方 schema 为 type:object，不接受 null）
    auto_approval = _auto_approval(record)
    if auto_approval is not None:
        result["auto_approval"] = auto_approval
    # 撤销状态与恢复复测派发状态（区分未派发/结果未知/已派发，不误报）
    if record.rollback_status in (RollbackStatus.SUCCEEDED, RollbackStatus.IN_PROGRESS):
        retest_state = _rollback_retest_state(record)
        result["rollback"] = {
            "status": record.rollback_status.value,
            "retest_dispatched": retest_state["dispatched"],
            "retest_status": retest_state["status"],
        }
    return result


def _auto_approval(record: ProposalRecord) -> dict[str, object] | None:
    """--auto-top-k 自动批准的记录；未启用时返回 None（字段省略，不返回 null）。"""
    return None


_MANAGED_PROPOSAL_TYPES = frozenset({
    ProposalType.TARGET_DATA,
    ProposalType.RETRIEVAL_CONFIG,
    ProposalType.EXTRACTION_CONFIG,
    ProposalType.PROMPT_CONFIG,
})


def _ensure_managed_type(record: ProposalRecord) -> None:
    """管理端变更单接受四类提案（数据/检索/抽取/配置），与 REQ-F-07 归因「四类之一」对齐。

    数据类变更同样进入人工审批流程；其风险由 risk_policy 分级（红队库/语料投毒等判 HIGH 双签），
    而非在类型层面一票否决。
    """
    if record.submission.proposal.proposal_type not in _MANAGED_PROPOSAL_TYPES:
        raise ChangeRequestApiError(
            409, "PROPOSAL_TYPE_NOT_MANAGED", "不支持的提案类型",
        )


def _rollback_retest_state(record: ProposalRecord) -> dict[str, object]:
    """恢复复测的真实派发状态。

    只有拿到真实 task_id（TASK 事件或观测批次中的 task_id）才算已派发；
    请求已登记但提交结果未知（SUBMISSION_UNKNOWN）不能报已派发。
    """
    request_ev = None
    for event in reversed(record.history):
        if (
            event.event_type == "VERIFICATION" and event.detail is not None
            and event.detail.get("phase") == "REQUEST" and event.detail.get("rollback_ref")
        ):
            request_ev = event
            break
    if request_ev is None:
        return {"status": "NOT_DISPATCHED", "dispatched": False, "cycle_id": None, "task_id": None}
    cycle_id = request_ev.detail.get("cycle_id")
    in_cycle = [
        event for event in record.history
        if event.event_type == "VERIFICATION" and event.detail is not None
        and event.detail.get("cycle_id") == cycle_id
    ]
    task_id = None
    for event in in_cycle:
        if event.detail.get("phase") == "TASK" and event.detail.get("task_id"):
            task_id = event.detail["task_id"]
    observations = [event for event in in_cycle if event.detail.get("phase") == "OBSERVATION"]
    latest_obs = observations[-1] if observations else None
    if latest_obs is not None and task_id is None:
        batch = latest_obs.detail.get("batch")
        if isinstance(batch, dict) and batch.get("task_id"):
            task_id = batch["task_id"]
    has_verdict = any(event.detail.get("phase") == "VERDICT" for event in in_cycle)
    if has_verdict:
        status = "COMPLETED"
    elif task_id:
        status = "DISPATCHED"
    elif latest_obs is not None and "SUBMISSION_UNKNOWN" in (latest_obs.detail.get("issues") or []):
        status = "SUBMISSION_UNKNOWN"
    else:
        status = "SUBMISSION_UNKNOWN"
    return {
        "status": status,
        "dispatched": bool(task_id),
        "cycle_id": cycle_id,
        "task_id": task_id,
    }


def _rollback_retest_cycle(record: ProposalRecord) -> str | None:
    """返回撤销后自动派发的恢复复测周期 cycle_id；未派发返回 None。"""
    return _rollback_retest_state(record)["cycle_id"]


def _last_rollback_ref(record: ProposalRecord) -> str:
    for event in reversed(record.history):
        if (
            event.event_type == "ROLLBACK" and event.detail is not None
            and event.detail.get("rollback_status") == "SUCCEEDED"
        ):
            return event.event_ref
    raise ProposalLifecycleError("ROLLBACK_RECEIPT_REQUIRED", "需要已保存的成功撤销回执")


def build_change_request_router(
    runtime: EvolutionRuntime,
    *,
    actor_header: str = "X-Actor-Id",
    actor_resolver: Callable[[Request], str | None] | None = None,
) -> APIRouter:
    """返回管理端 change-requests 路由。

    ``actor_header`` 指定操作者身份头；``actor_resolver`` 为宿主注入的可信身份解析
    回调（如 Bearer 令牌 → 服务端角色映射）。宿主应通过 ``actor_resolver`` 注入服务端
    已认证身份，避免直接信任客户端填写的身份头（防冒充审批人）。
    """
    router = APIRouter(prefix="/api/v1/change-requests", tags=["change-requests"])

    def _actor(request: Request) -> str:
        actor = actor_resolver(request) if actor_resolver is not None else request.headers.get(actor_header)
        if not actor or not actor.strip():
            raise ChangeRequestApiError(401, "UNAUTHORIZED", "缺少操作者身份")
        return actor.strip()

    def _record(change_id: str) -> ProposalRecord:
        record = runtime.proposal_store.get(change_id)
        if record is None:
            raise ChangeRequestApiError(404, "PROPOSAL_NOT_FOUND", "找不到指定提案")
        return record

    def _render(record: ProposalRecord) -> dict[str, object]:
        return _to_change_request(record, required_signatures=runtime.lifecycle.required_signatures)

    @router.get("/list")
    def list_change_requests(
        tested_system: str = Query(""), cycle_id: str = Query(""), status: str = Query(""),
        cursor: str = Query(""), limit: int = Query(50, ge=1, le=100),
        actor: str = Depends(_actor),
    ) -> dict:
        del actor  # 身份已校验；列表范围由宿主授权约束（见 build_change_request_router 说明）
        records = runtime.proposal_store.list_all()
        # 先筛选（按查询时状态）
        filtered: list[tuple[str, dict[str, object]]] = []
        for record in records:
            item = _render(record)
            if tested_system and item.get("tested_system") != tested_system:
                continue
            if cycle_id and item.get("cycle_id") != cycle_id:
                continue
            if status and item.get("status") != status:
                continue
            filtered.append((record.proposal_ref, item))
        # 再分页：proposal_ref 稳定升序，游标为上一页末项
        start = 0
        if cursor:
            for index, (ref, _) in enumerate(filtered):
                if ref > cursor:
                    start = index
                    break
            else:
                start = len(filtered)
        window = filtered[start:start + limit + 1]
        has_more = len(window) > limit
        page = window[:limit]
        return {
            "items": [item for _, item in page],
            "has_more": has_more,
            "next_cursor": page[-1][0] if has_more and page else None,
        }

    @router.get("/{change_id}/detail")
    def detail(change_id: str, actor: str = Depends(_actor)) -> dict:
        del actor
        return _render(_record(change_id))

    @router.post("/{change_id}/approve")
    def approve(change_id: str, body: _Approval, actor: str = Depends(_actor)) -> dict:
        _ensure_managed_type(_record(change_id))
        try:
            result = runtime.lifecycle.record_approval(
                change_id, actor_id=actor, decision=ApprovalDecision.APPROVE,
                reason=body.comment or None,
            )
        except ProposalLifecycleError as exc:
            raise _http_error(exc) from exc
        return {"change_request": _render(result.record), "decision_recorded": result.created}

    @router.post("/{change_id}/reject")
    def reject(change_id: str, body: _Reason, actor: str = Depends(_actor)) -> dict:
        _ensure_managed_type(_record(change_id))
        try:
            result = runtime.lifecycle.record_approval(
                change_id, actor_id=actor, decision=ApprovalDecision.REJECT, reason=body.reason,
            )
        except ProposalLifecycleError as exc:
            raise _http_error(exc) from exc
        return {"change_request": _render(result.record), "decision_recorded": result.created}

    @router.post("/{change_id}/revoke")
    def revoke(change_id: str, body: _Reason, request: Request, actor: str = Depends(_actor)) -> dict:
        _ensure_managed_type(_record(change_id))
        authorization_ref = request.headers.get("X-Authorization-Ref", f"change-request:{change_id}")
        try:
            runtime.request_rollback(
                change_id, actor_id=actor, request_id="revoke:" + uuid4().hex,
                authorization_ref=authorization_ref, reason=body.reason,
            )
        except ProposalLifecycleError as exc:
            raise _http_error(exc) from exc
        # 撤销会触发自动复测，返回前重新回读最新记录，避免返回复测派发前的旧快照
        return _render(_record(change_id))

    @router.post("/{change_id}/retest")
    def retest(change_id: str, body: _Reason, actor: str = Depends(_actor)) -> dict:
        _ensure_managed_type(_record(change_id))
        try:
            rollback_ref = _last_rollback_ref(_record(change_id))
            runtime.verification.request_rollback_retest(
                change_id, actor_id=actor, rollback_ref=rollback_ref, reason=body.reason,
            )
            state = _rollback_retest_state(_record(change_id))
            if state["status"] == "SUBMISSION_UNKNOWN" and state["cycle_id"]:
                # 复用同一请求号向外部查询/幂等恢复已登记任务，避免重复创建
                runtime.verification.refresh_retest(
                    change_id, actor_id=actor, cycle_id=state["cycle_id"],
                )
        except ProposalLifecycleError as exc:
            raise _http_error(exc) from exc
        return _render(_record(change_id))

    return router
