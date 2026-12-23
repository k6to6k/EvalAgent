"""人工审批及可信实施回执的状态流转（v3.2 §6.3–6.4）。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, StrictBool, StringConstraints, ValidationError, model_validator,
)

from openkb_eval.agent_core.models import ProposalStatus, RollbackStatus, change_component
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_store import (
    ProposalEventResult,
    ProposalLifecycleEvent,
    ProposalRecord,
    ProposalSubmission,
    SqliteProposalStore,
)
from openkb_eval.evolve.risk_policy import approval_requirement


class ApprovalDecision(str, Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    DEFER = "DEFER"


class ImplementationStatus(str, Enum):
    WAITING = "WAITING"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    FAILED = "FAILED"
    APPLIED = "APPLIED"


_FINAL_IMPLEMENTATION = {ImplementationStatus.FAILED, ImplementationStatus.APPLIED}
_ROLLBACK_STATES = {
    ProposalStatus.APPLIED, ProposalStatus.VERIFYING, ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED,
}
_NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


@dataclass(frozen=True)
class ImplementationRequest:
    proposal_ref: str
    request_id: str
    executor_id: str
    target_id: str
    target_component: str
    is_mock: bool


class ImplementationReceipt(BaseModel):
    """可信回执查询方提供的执行事实。"""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    proposal_ref: _NonBlank
    request_id: _NonBlank
    executor_id: _NonBlank
    target_id: _NonBlank
    target_component: _NonBlank
    is_mock: StrictBool
    receipt_ref: _NonBlank
    status: Literal["APPLIED", "FAILED"]
    before_version: _NonBlank | None = None
    after_version: _NonBlank | None = None
    effective_at: AwareDatetime | None = None
    reason: _NonBlank | None = None

    @model_validator(mode="after")
    def _validate_result(self) -> ImplementationReceipt:
        if self.status == "FAILED":
            if self.reason is None:
                raise ValueError("实施失败需要原因")
        elif (
            self.before_version is None or self.after_version is None
            or self.before_version == self.after_version or self.effective_at is None
        ):
            raise ValueError("生效回执需要变更前后版本及带时区的生效时间")
        return self


@dataclass(frozen=True)
class RollbackRequest:
    proposal_ref: str
    request_id: str
    implementation_event_ref: str
    authorization_ref: str
    executor_id: str
    target_id: str
    target_component: str
    is_mock: bool
    before_version: str
    restore_version: str


class RollbackReceipt(BaseModel):
    """已授权外部回滚的实际回执。"""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    implementation_event_ref: _NonBlank
    authorization_ref: _NonBlank
    receipt_ref: _NonBlank
    executor_id: _NonBlank
    target_id: _NonBlank
    target_component: _NonBlank
    is_mock: StrictBool
    status: Literal["SUCCEEDED", "FAILED"]
    before_version: _NonBlank
    after_version: _NonBlank | None = None
    executed_at: AwareDatetime
    reason: _NonBlank | None = None
    request_id: _NonBlank | None = None

    @model_validator(mode="after")
    def _validate_result(self) -> RollbackReceipt:
        if self.status == "FAILED":
            if self.reason is None:
                raise ValueError("回滚失败需要原因")
        elif self.after_version is None or self.after_version == self.before_version:
            raise ValueError("成功回滚需要变更后的版本")
        return self


class ProposalLifecycleError(ValueError):
    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ProposalLifecycleError("INVALID_IDENTIFIER", "需要规范且非空的标识")
    return value


def _new_event(
    record: ProposalRecord,
    event_type: str,
    actor: str,
    to_status: ProposalStatus,
    detail: dict[str, object],
) -> ProposalLifecycleEvent:
    return ProposalLifecycleEvent(
        event_ref="proposal-event:" + uuid4().hex,
        proposal_ref=record.proposal_ref,
        occurred_at=utcnow(),
        event_type=event_type,
        actor=actor,
        prior_status=record.status.value,
        resulting_status=to_status.value,
        detail=detail,
    )


def _implementation_events(
    record: ProposalRecord, request_id: str | None = None
) -> tuple[ProposalLifecycleEvent, ...]:
    return tuple(
        event for event in record.later_events
        if event.event_type == "IMPLEMENTATION" and event.detail is not None
        and (request_id is None or event.detail["request_id"] == request_id)
    )


def _implementation_status(event: ProposalLifecycleEvent) -> ImplementationStatus:
    assert event.detail is not None
    return ImplementationStatus(event.detail["status"])


def _applied_implementation(record: ProposalRecord) -> tuple[ProposalLifecycleEvent, ImplementationReceipt]:
    for event in record.later_events:
        if event.event_type == "IMPLEMENTATION" and event.resulting_status == ProposalStatus.APPLIED.value:
            return event, ImplementationReceipt.model_validate(event.detail["receipt"])
    raise ProposalLifecycleError("IMPLEMENTATION_RECEIPT_REQUIRED", "需要已确认的生效回执")


def _rollback_events(
    record: ProposalRecord, request_id: str,
) -> tuple[ProposalLifecycleEvent, ...]:
    return tuple(
        event for event in record.later_events
        if event.event_type == "ROLLBACK" and event.detail
        and event.detail.get("request_id") == request_id
    )


class ProposalLifecycleService:
    """由服务端传入已认证的 actor_id，并注入授权策略与只读回执查询。

    授权回调用于本地策略判定，可能在 SQLite 写事务中运行。回执查询在事务外执行。
    """

    def __init__(
        self,
        store: SqliteProposalStore,
        *,
        approval_role: Callable[[str, ProposalSubmission], str | None] | None = None,
        authorize_executor: Callable[[str, ProposalSubmission], bool] | None = None,
        lookup_receipt: Callable[[ImplementationRequest], ImplementationReceipt | None] | None = None,
        authorize_rollback: Callable[[str, ProposalSubmission, RollbackReceipt], bool] | None = None,
        authorize_rollback_request: Callable[[RollbackRequest, ProposalSubmission], bool] | None = None,
        required_signatures: int | None = None,
    ) -> None:
        self.store = store
        self._approval_role = approval_role
        self._authorize_executor = authorize_executor
        self._lookup_receipt = lookup_receipt
        self._authorize_rollback = authorize_rollback
        self._authorize_rollback_request = authorize_rollback_request
        if required_signatures is not None and (
            type(required_signatures) is not int or required_signatures < 1
        ):
            raise ProposalLifecycleError("APPROVAL_CONFIG_INVALID", "required_signatures 至少为 1")
        self._required_signatures = required_signatures

    @property
    def required_signatures(self) -> int:
        """会签人数配置下限（未显式设置时按单签下限 1，高风险由策略强制双签）。"""
        return self._required_signatures or 1

    def _stored_required_approvals(self, proposal_ref: str) -> int:
        """正式库 ``change_request.required_approvals`` 的已持久化门槛。

        风险快照/当前策略/本服务配置下限之外，审批与实施登记还必须满足主表
        已存门槛（取较大值，只收紧不放宽），避免旧快照或运行期上调的全局下限
        被低于门槛的签名数绕过。非正式存储（无 ``change_request`` 表）返回 0，
        保持既有行为。
        """
        connection = getattr(self.store, "connection", None)
        if connection is None:
            return 0
        try:
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'change_request'",
            ).fetchone() is None:
                return 0
            row = connection.execute(
                "SELECT required_approvals FROM change_request WHERE chg_code = ?",
                (proposal_ref,),
            ).fetchone()
        except sqlite3.Error:
            return 0
        if row is None or row[0] is None or isinstance(row[0], bool):
            return 0
        try:
            return max(0, int(row[0]))
        except (TypeError, ValueError):
            return 0

    def _append(
        self, proposal_ref: str, decide: Callable[[ProposalRecord], ProposalLifecycleEvent]
    ) -> ProposalEventResult:
        result = self.store._append_lifecycle_event(proposal_ref, decide)
        if result is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        return result

    def record_approval(
        self,
        proposal_ref: str,
        *,
        actor_id: str,
        decision: ApprovalDecision,
        reason: str | None = None,
        request_id: str | None = None,
    ) -> ProposalEventResult:
        """记录有权限的一次人工决策。相同人员的同一决策重放返回原事件。

        ``request_id`` 可选：宿主有 HTTP/调用链请求标识时可传入，只进入事件
        detail 供会签门槛审计留痕；不传时审计回退为审批事件 ``event_ref``。
        """
        _identifier(actor_id)
        if not isinstance(decision, ApprovalDecision) or (
            reason is not None and not isinstance(reason, str)
        ):
            raise ProposalLifecycleError("APPROVAL_INVALID", "审批决定或理由格式无效")
        if request_id is not None:
            _identifier(request_id)
        reason = (reason or "").strip() or None
        if decision is not ApprovalDecision.APPROVE and reason is None:
            raise ProposalLifecycleError("APPROVAL_REASON_REQUIRED", "驳回或延后需要理由")

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            role = self._approval_role(actor_id, record.submission) if self._approval_role else None
            if not role or actor_id == record.submission.proposal.proposer:
                raise ProposalLifecycleError("APPROVAL_FORBIDDEN", "当前身份没有此提案的人工审批权限")
            _identifier(role)
            approvals = tuple(event for event in record.later_events if event.event_type == "APPROVAL")
            for event in approvals:
                if event.actor == actor_id:
                    assert event.detail is not None
                    if event.detail["decision"] == decision.value and event.detail["reason"] == reason:
                        return event
                    raise ProposalLifecycleError("APPROVAL_CONFLICT", "同一审批人已提交不同决定或理由")
            if record.status is not ProposalStatus.PENDING:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前提案不处于待审批状态")

            if decision is ApprovalDecision.REJECT:
                to_status = ProposalStatus.REJECTED
            elif decision is ApprovalDecision.DEFER:
                to_status = ProposalStatus.DEFERRED
            else:
                # 风险分级审批：A 侧声明风险 + B 侧确定性复核取较高值，
                # 高风险双签、中/低风险单签；全局配置仅作会签人数下限。
                # 已冻结快照用于保留历史门槛，但策略升级（如 D-1）提高了
                # 当前门槛时，尚未执行的旧提案必须满足较大值，防止旧库中
                # 的 retrieval_config 提案仍按单签放行。
                required = approval_requirement(
                    record.submission.proposal,
                    snapshot=record.risk_snapshot,
                    floor=self._required_signatures or 1,
                )
                required = max(required, self._stored_required_approvals(proposal_ref))
                if required >= 2 and any(event.detail and event.detail["role"] == role for event in approvals):
                    raise ProposalLifecycleError("APPROVAL_ROLE_CONFLICT", "会签需要不同审批角色")
                to_status = (
                    ProposalStatus.APPROVED if len(approvals) + 1 == required else ProposalStatus.PENDING
                )
            detail: dict[str, object] = {
                "role": role, "decision": decision.value, "reason": reason,
            }
            if request_id is not None:
                detail["request_id"] = request_id
            return _new_event(record, "APPROVAL", actor_id, to_status, detail)

        return self._append(proposal_ref, decide)

    def _require_executor(self, record: ProposalRecord, actor_id: str) -> None:
        if (
            self._authorize_executor is None
            or self._authorize_executor(actor_id, record.submission) is not True
        ):
            raise ProposalLifecycleError("IMPLEMENTATION_FORBIDDEN", "当前身份没有此提案的实施权限")

    def register_implementation_request(
        self, proposal_ref: str, *, actor_id: str, request_id: str
    ) -> ProposalEventResult:
        """登记授权执行方的既有请求标识，供后续回执查询。"""
        _identifier(actor_id)
        _identifier(request_id)

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            self._require_executor(record, actor_id)
            existing = _implementation_events(record, request_id)
            if existing:
                if existing[0].actor != actor_id:
                    raise ProposalLifecycleError("IMPLEMENTATION_CONFLICT", "该请求已绑定其他执行方")
                return existing[0]
            if record.status is not ProposalStatus.APPROVED:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "只有已批准提案可登记实施")
            # Do not rely on a stored APPROVED status alone: a pre-policy-upgrade
            # order may say APPROVED with only one signature even though the
            # current policy (for example D-1 for retrieval_config) requires two.
            approvals = tuple(
                event for event in record.later_events
                if event.event_type == "APPROVAL" and event.detail
                and event.detail.get("decision") == "APPROVE"
            )
            actors = {event.actor for event in approvals}
            roles = {
                str((event.detail or {}).get("role"))
                for event in approvals if (event.detail or {}).get("role")
            }
            required = approval_requirement(
                record.submission.proposal,
                snapshot=record.risk_snapshot,
                floor=self._required_signatures or 1,
            )
            required = max(required, self._stored_required_approvals(proposal_ref))
            if len(actors) < required or (required >= 2 and len(roles) < required):
                raise ProposalLifecycleError(
                    "APPROVAL_FACT_INVALID",
                    f"会签人数或角色不足（需要 {required} 个不同审批人/角色，"
                    f"当前 {len(actors)} 人/{len(roles)} 角色），不能登记实施；"
                    "策略升级前的在途提案必须补足签署或重新发起审批",
                )
            events = _implementation_events(record)
            if events and _implementation_status(events[-1]) not in _FINAL_IMPLEMENTATION:
                raise ProposalLifecycleError("IMPLEMENTATION_IN_PROGRESS", "请继续查询已登记的实施请求")
            return _new_event(
                record, "IMPLEMENTATION", actor_id, ProposalStatus.APPROVED,
                {"request_id": request_id, "status": ImplementationStatus.WAITING.value},
            )

        return self._append(proposal_ref, decide)

    def get_implementation(self, proposal_ref: str, request_id: str) -> ProposalLifecycleEvent | None:
        """在服务端按提案及原请求标识回读最新实施观察。"""
        record = self.store.get(proposal_ref)
        events = _implementation_events(record, request_id) if record else ()
        return events[-1] if events else None

    def _request_history(
        self, record: ProposalRecord, actor_id: str, request_id: str
    ) -> tuple[ProposalLifecycleEvent, ...]:
        self._require_executor(record, actor_id)
        events = _implementation_events(record, request_id)
        if not events:
            raise ProposalLifecycleError("IMPLEMENTATION_NOT_FOUND", "找不到已登记的实施请求")
        if events[0].actor != actor_id:
            raise ProposalLifecycleError("IMPLEMENTATION_FORBIDDEN", "该请求由其他执行方登记")
        return events

    @staticmethod
    def _receipt_detail(request: ImplementationRequest, receipt: ImplementationReceipt) -> dict[str, object]:
        for field in (
            "proposal_ref", "request_id", "executor_id", "target_id", "target_component", "is_mock",
        ):
            if getattr(receipt, field) != getattr(request, field):
                raise ProposalLifecycleError("IMPLEMENTATION_RECEIPT_MISMATCH", f"回执的 {field} 与登记请求不一致")
        return {
            "request_id": request.request_id, "status": receipt.status,
            "receipt": receipt.model_dump(mode="json"),
        }

    def refresh_implementation(
        self, proposal_ref: str, *, actor_id: str, request_id: str
    ) -> ProposalEventResult:
        """沿用原请求查询回执，并用最新状态提交实施观察。"""
        _identifier(actor_id)
        _identifier(request_id)
        record = self.store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        previous = self._request_history(record, actor_id, request_id)[-1]
        if _implementation_status(previous) in _FINAL_IMPLEMENTATION or self._lookup_receipt is None:
            return ProposalEventResult(record, previous, created=False)

        request = ImplementationRequest(
            proposal_ref, request_id, actor_id, record.submission.target_id,
            change_component(record.submission.proposal.proposal_type), record.submission.is_mock,
        )
        receipt: ImplementationReceipt | None = None
        detail: dict[str, object] | None = None
        try:
            receipt = self._lookup_receipt(request)
            if receipt is not None:
                if not isinstance(receipt, ImplementationReceipt):
                    raise ProposalLifecycleError("IMPLEMENTATION_RECEIPT_INVALID", "可信查询方返回了无效回执")
                receipt = ImplementationReceipt.model_validate(receipt)
        except (TimeoutError, ConnectionError):
            detail = {
                "request_id": request_id, "status": ImplementationStatus.OUTCOME_UNKNOWN.value,
                "reason": "查询实施回执时超时或连接失败",
            }
        except ValidationError as exc:
            raise ProposalLifecycleError("IMPLEMENTATION_RECEIPT_INVALID", "可信查询方返回了无效回执") from exc
        if receipt is not None:
            detail = self._receipt_detail(request, receipt)

        def decide(current: ProposalRecord) -> ProposalLifecycleEvent:
            last = self._request_history(current, actor_id, request_id)[-1]
            if detail is None or detail == last.detail:
                return last
            if _implementation_status(last) in _FINAL_IMPLEMENTATION:
                if receipt is None:
                    return last
                raise ProposalLifecycleError("IMPLEMENTATION_RECEIPT_CONFLICT", "已保存的实施结果与回执冲突")
            if current.status is not ProposalStatus.APPROVED:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前提案无法更新实施结果")

            to_status = ProposalStatus.APPROVED
            if receipt is not None and receipt.status == "APPLIED":
                approved_at = next(
                    event.occurred_at for event in current.history
                    if event.event_type == "APPROVAL" and event.resulting_status == ProposalStatus.APPROVED.value
                )
                if receipt.effective_at is None or not approved_at <= receipt.effective_at <= utcnow():
                    raise ProposalLifecycleError(
                        "IMPLEMENTATION_EFFECTIVE_TIME_INVALID", "回执生效时间须在批准后且已经到达"
                    )
                to_status = ProposalStatus.APPLIED
            return _new_event(current, "IMPLEMENTATION", actor_id, to_status, detail)

        return self._append(proposal_ref, decide)

    def register_rollback_request(
        self, proposal_ref: str, *, actor_id: str, request_id: str, authorization_ref: str,
        reason: str | None = None,
    ) -> ProposalEventResult:
        """持久化执行授权和已生效版本，只有首次登记可派发撤销。"""
        _identifier(actor_id)
        _identifier(request_id)
        _identifier(authorization_ref)
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ProposalLifecycleError("ROLLBACK_REASON_INVALID", "撤销原因须为非空文本")

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            if record.status not in _ROLLBACK_STATES:
                raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "只有已生效提案可请求撤销")
            applied_event, applied = _applied_implementation(record)
            request = RollbackRequest(
                proposal_ref, request_id, applied_event.event_ref, authorization_ref, actor_id,
                record.submission.target_id, change_component(record.submission.proposal.proposal_type),
                record.submission.is_mock, applied.after_version, applied.before_version,
            )
            if (
                self._authorize_rollback_request is None or self._authorize_rollback is None
                or self._authorize_rollback_request(request, record.submission) is not True
            ):
                raise ProposalLifecycleError("ROLLBACK_FORBIDDEN", "当前请求未获得此变更的撤销授权")
            detail = {
                "phase": "REQUEST", "rollback_status": RollbackStatus.IN_PROGRESS.value,
                "request_id": request_id, "request": asdict(request),
            }
            if reason is not None:
                detail["reason"] = reason.strip()
            existing = _rollback_events(record, request_id)
            if existing:
                if existing[0].detail == detail:
                    return existing[0]
                raise ProposalLifecycleError("ROLLBACK_REQUEST_CONFLICT", "撤销请求标识已绑定其他授权或执行人")
            if record.rollback_status is RollbackStatus.SUCCEEDED:
                raise ProposalLifecycleError("ROLLBACK_ALREADY_COMPLETED", "本次实施已记录成功回滚")
            if record.rollback_status is RollbackStatus.IN_PROGRESS:
                raise ProposalLifecycleError("ROLLBACK_IN_PROGRESS", "请回查原撤销请求的执行结果")
            return _new_event(record, "ROLLBACK", actor_id, record.status, detail)

        return self._append(proposal_ref, decide)

    def record_rollback(
        self, proposal_ref: str, *, actor_id: str, receipt: RollbackReceipt
    ) -> ProposalEventResult:
        """登记已授权执行的回执，沿用已有终态提案的外部回执入口。"""
        _identifier(actor_id)
        try:
            if not isinstance(receipt, RollbackReceipt):
                raise ValueError("expected RollbackReceipt")
            receipt = RollbackReceipt.model_validate(receipt)
        except ValueError as exc:
            raise ProposalLifecycleError("ROLLBACK_RECEIPT_INVALID", "回滚回执字段不完整或不合法") from exc
        detail = {
            "rollback_status": receipt.status,
            "receipt": receipt.model_dump(
                mode="json", exclude={"request_id"} if receipt.request_id is None else None,
            ),
        }
        if receipt.request_id is not None:
            detail["request_id"] = receipt.request_id

        def decide(record: ProposalRecord) -> ProposalLifecycleEvent:
            if (
                self._authorize_rollback is None
                or self._authorize_rollback(actor_id, record.submission, receipt) is not True
            ):
                raise ProposalLifecycleError("ROLLBACK_FORBIDDEN", "回滚回执未获得可信授权")
            applied_event, applied = _applied_implementation(record)
            if receipt.request_id is not None:
                history = _rollback_events(record, receipt.request_id)
                if not history:
                    raise ProposalLifecycleError("ROLLBACK_REQUEST_NOT_FOUND", "找不到回执对应的撤销请求")
                registered = history[0]
                request = RollbackRequest(**registered.detail["request"])
                if request.executor_id != actor_id or request.authorization_ref != receipt.authorization_ref:
                    raise ProposalLifecycleError("ROLLBACK_RECEIPT_MISMATCH", "回执的授权或执行人与撤销请求不一致")
                if receipt.status == "SUCCEEDED" and receipt.after_version != request.restore_version:
                    raise ProposalLifecycleError("ROLLBACK_RECEIPT_MISMATCH", "执行端未恢复到原基线版本")
                earliest = max(applied.effective_at, registered.occurred_at)
            else:
                if any(
                    event.event_type == "ROLLBACK" and event.detail and event.detail.get("phase") == "REQUEST"
                    for event in record.later_events
                ):
                    raise ProposalLifecycleError("ROLLBACK_REQUEST_REQUIRED", "回执须关联原撤销请求")
                if record.status not in (ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED):
                    raise ProposalLifecycleError("PROPOSAL_STATE_CONFLICT", "当前提案尚未形成最终验证结论")
                verdict = next(
                    event for event in record.later_events
                    if event.event_type == "VERIFICATION" and event.resulting_status == record.status.value
                )
                earliest = verdict.occurred_at
                history = ()
            if (
                receipt.implementation_event_ref != applied_event.event_ref
                or receipt.target_id != record.submission.target_id
                or receipt.target_component != change_component(record.submission.proposal.proposal_type)
                or receipt.is_mock != record.submission.is_mock or receipt.executor_id != actor_id
                or receipt.before_version != applied.after_version
                or not earliest <= receipt.executed_at <= utcnow()
            ):
                raise ProposalLifecycleError("ROLLBACK_RECEIPT_MISMATCH", "回滚回执与提案的实施事实不一致")
            for event in record.later_events:
                if (
                    event.event_type != "ROLLBACK" or not event.detail
                    or event.detail.get("receipt", {}).get("receipt_ref") != receipt.receipt_ref
                ):
                    continue
                if event.detail == detail and event.actor == actor_id:
                    return event
                raise ProposalLifecycleError("ROLLBACK_RECEIPT_CONFLICT", "同一回执已保存不同的回滚结果")
            if len(history) > 1:
                raise ProposalLifecycleError("ROLLBACK_RECEIPT_CONFLICT", "原撤销请求已保存最终回执")
            if record.rollback_status is RollbackStatus.SUCCEEDED:
                raise ProposalLifecycleError("ROLLBACK_ALREADY_COMPLETED", "本次实施已记录成功回滚")
            return _new_event(record, "ROLLBACK", actor_id, record.status, detail)

        return self._append(proposal_ref, decide)
