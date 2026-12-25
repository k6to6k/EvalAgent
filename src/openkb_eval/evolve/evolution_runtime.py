"""B 侧 Evolution 装配与基于 run_id 的审计回读。"""

from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import AgentRunLog, ProposalStatus, ProposalType, StageName, change_component
from openkb_eval.agent_core.persistence import SqliteRunLogStore
from openkb_eval.evolve.change_executor import ChangeExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationReceipt, ImplementationRequest, ProposalLifecycleError, ProposalLifecycleService,
    RollbackReceipt, RollbackRequest, _rollback_events,
)
from openkb_eval.evolve.proposal_store import (
    ProposalEventResult, ProposalRecord, ProposalSubmission, SqliteProposalStore,
)
from openkb_eval.evolve.proposal_verification import ProposalVerificationService
from openkb_eval.evolve.stages.evolution import EvolutionStage
from openkb_eval.evolve.verification_metric import VerificationMetricBatch, VerificationRequest
from openkb_eval.evolve.verification_summary import verification_summary

if TYPE_CHECKING:
    from openkb_eval.evolve.sqlite_repository import EvaluationRepository


class EvolutionAuthorization(Protocol):
    """宿主基于已认证主体和提案作用域提供权限判断。"""

    def approval_role(self, actor_id: str, source: ProposalSubmission) -> str | None: ...

    def authorize_executor(self, actor_id: str, source: ProposalSubmission) -> bool: ...

    def authorize_verification(self, actor_id: str, source: ProposalSubmission) -> bool: ...

    def authorize_judgment(self, actor_id: str, source: ProposalSubmission) -> bool: ...

    def authorize_rollback(
        self, actor_id: str, source: ProposalSubmission, receipt: RollbackReceipt,
    ) -> bool: ...


class EvolutionMetricProvider(Protocol):
    """将可信执行侧的发布结果映射为本地复测契约。"""

    def read_baseline(self, task_id: str, batch_id: str) -> VerificationMetricBatch | None: ...

    def submit_retest(self, request: VerificationRequest) -> str | None: ...

    def lookup_retest(self, request: VerificationRequest) -> VerificationMetricBatch | None: ...


class EvolutionRollbackProvider(Protocol):
    """受信执行端对指定生效版本执行恢复，并可用原请求标识查证结果。"""

    def execute_rollback(self, request: RollbackRequest) -> RollbackReceipt | None: ...

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None: ...


@dataclass(frozen=True)
class RollbackOutcome:
    rollback: ProposalEventResult
    retest: VerificationRequest | None = None
    retest_error_code: str | None = None


@dataclass(frozen=True)
class GainEvaluationOutcome:
    verdict: ProposalEventResult
    rollback: RollbackOutcome | None = None
    rollback_error_code: str | None = None


@dataclass(frozen=True)
class EvolutionProposalTrace:
    record: ProposalRecord
    linked_in_run_log: bool
    archive_ref: str | None


@dataclass(frozen=True)
class EvolutionRunTrace:
    run_id: str
    log: AgentRunLog | None
    proposals: tuple[EvolutionProposalTrace, ...]
    unresolved_proposal_refs: tuple[str, ...]


class EvolutionRuntime:
    """装配 B 侧阶段、审计存储和后续生命周期服务。

    Runner 到达第五阶段后提交归因提案。后续由宿主调用审批、实施和复测服务继续处理。
    宿主可通过 run_log_path 提供独立的运行日志库，默认与提案共用同一个 SQLite 文件。
    """

    def __init__(
        self,
        path: str | Path | EvaluationRepository,
        *,
        run_log_path: str | Path | None = None,
        authorized_targets: Collection[tuple[str, ProposalType, str]] | None = None,
        authorization: EvolutionAuthorization | None = None,
        lookup_implementation: Callable[[ImplementationRequest], ImplementationReceipt | None] | None = None,
        metric: EvolutionMetricProvider | None = None,
        required_signatures: int | None = None,
        approval_role: Callable[[str, ProposalSubmission], str | None] | None = None,
        rollback: EvolutionRollbackProvider | None = None,
        config_executor: ChangeExecutor | None = None,
        authorize_rollback_request: Callable[[RollbackRequest, ProposalSubmission], bool] | None = None,
        rollback_retest_actor: str | None = None,
        rollback_period: timedelta = timedelta(days=1),
    ) -> None:
        if rollback_period <= timedelta():
            raise ConfigError("撤销复测周期必须为正", error_code="VERIFICATION_CYCLE_INVALID")
        self._rollback_period = rollback_period
        if not str(path).strip() or str(path) == ":memory:":
            raise ConfigError("Evolution 装配需要 SQLite 文件路径", error_code="EVOLUTION_DB_PATH_REQUIRED")
        if run_log_path is not None and (not str(run_log_path).strip() or str(run_log_path) == ":memory:"):
            raise ConfigError("运行日志需要 SQLite 文件路径", error_code="RUN_LOG_DB_PATH_REQUIRED")
        self._config_executor = config_executor
        if config_executor is not None:
            if rollback is not None or lookup_implementation is not None:
                raise ConfigError("配置执行端已绑定实施及撤销回执", error_code="EXECUTOR_CONFLICT")
            lookup_implementation = config_executor.lookup_implementation
            rollback = config_executor
        with ExitStack() as resources:
            if isinstance(path, (str, Path)):
                self.proposal_store = resources.enter_context(SqliteProposalStore(path))
                log_path = path if run_log_path is None else run_log_path
                self.run_log_store = resources.enter_context(SqliteRunLogStore(log_path))
            else:
                if run_log_path is not None or required_signatures not in (None, path.required_signatures):
                    raise ConfigError("标准库须统一日志和审批配置", error_code="REPOSITORY_CONFIG_CONFLICT")
                self.proposal_store = path.proposals
                self.run_log_store = path
                required_signatures = path.required_signatures
            self.stage = EvolutionStage(self.proposal_store, authorized_targets=authorized_targets)
            if approval_role is None and authorization is not None:
                approval_role = authorization.approval_role
            self.lifecycle = ProposalLifecycleService(
                self.proposal_store,
                approval_role=approval_role,
                authorize_executor=authorization.authorize_executor if authorization is not None else None,
                lookup_receipt=lookup_implementation,
                authorize_rollback=authorization.authorize_rollback if authorization is not None else None,
                authorize_rollback_request=authorize_rollback_request,
                required_signatures=required_signatures,
            )
            self.verification = ProposalVerificationService(
                self.proposal_store,
                authorize_verification=authorization.authorize_verification if authorization is not None else None,
                authorize_judgment=authorization.authorize_judgment if authorization is not None else None,
                read_baseline=metric.read_baseline if metric is not None else None,
                submit_retest=metric.submit_retest if metric is not None else None,
                lookup_retest=metric.lookup_retest if metric is not None else None,
            )
            self._resources = resources.pop_all()
        self._rollback = rollback
        self._rollback_retest_actor = rollback_retest_actor

    def apply_config(self, proposal_ref: str, *, actor_id: str, request_id: str) -> ProposalEventResult:
        """会签和执行授权通过后，变更配置并回读持久化回执。"""
        if self._config_executor is None:
            raise ProposalLifecycleError("CONFIG_EXECUTOR_REQUIRED", "缺少绑定的配置执行端")
        registered = self.lifecycle.register_implementation_request(
            proposal_ref, actor_id=actor_id, request_id=request_id,
        )
        source = registered.record.submission
        request = ImplementationRequest(
            proposal_ref, request_id, actor_id, source.target_id,
            change_component(source.proposal.proposal_type), source.is_mock,
        )
        plan = next((
            item.detail["plan"] for item in registered.record.later_events
            if item.event_type == "VERIFICATION" and (item.detail or {}).get("phase") == "PLAN"
        ), None)
        self._config_executor.apply(
            request, source, expected_version=plan["baseline"]["system_version"] if plan else None,
        )
        return self.lifecycle.refresh_implementation(proposal_ref, actor_id=actor_id, request_id=request_id)

    def request_rollback(
        self, proposal_ref: str, *, actor_id: str, request_id: str, authorization_ref: str,
        reason: str | None = None,
    ) -> RollbackOutcome:
        """首次登记后执行撤销。重放或超时时沿用原请求查询结果。"""
        if self._rollback is None:
            raise ProposalLifecycleError("ROLLBACK_EXECUTION_UNAVAILABLE", "需要配置可信撤销执行端")
        registered = self.lifecycle.register_rollback_request(
            proposal_ref, actor_id=actor_id, request_id=request_id, authorization_ref=authorization_ref,
            reason=reason,
        )
        history = _rollback_events(registered.record, request_id)
        if len(history) > 1:
            return self._after_rollback(ProposalEventResult(registered.record, history[-1], created=False))
        request = RollbackRequest(**registered.event.detail["request"])
        try:
            receipt = (
                self._rollback.execute_rollback(request) if registered.created or self._config_executor is not None
                else self._rollback.lookup_rollback(request)
            )
        except (TimeoutError, ConnectionError):
            receipt = None
        if receipt is None:
            return RollbackOutcome(registered)
        if not isinstance(receipt, RollbackReceipt) or receipt.request_id != request_id:
            raise ProposalLifecycleError("ROLLBACK_RECEIPT_MISMATCH", "执行端回执未关联原撤销请求")
        return self.record_rollback_receipt(proposal_ref, actor_id=actor_id, receipt=receipt)

    def record_rollback_receipt(
        self, proposal_ref: str, *, actor_id: str, receipt: RollbackReceipt,
    ) -> RollbackOutcome:
        """提交可信执行回执，成功后自动派发同基线复测。"""
        return self._after_rollback(
            self.lifecycle.record_rollback(proposal_ref, actor_id=actor_id, receipt=receipt)
        )

    def _after_rollback(self, result: ProposalEventResult) -> RollbackOutcome:
        detail = result.event.detail or {}
        if detail.get("request_id") is None or detail["rollback_status"] != "SUCCEEDED":
            return RollbackOutcome(result)
        try:
            retest = self.verification.request_rollback_retest(
                result.record.proposal_ref, actor_id=self._rollback_retest_actor or result.event.actor,
                rollback_ref=result.event.event_ref, window=self._rollback_period,
            )
        except ProposalLifecycleError as exc:
            # 回执已提交。宿主修复派发依赖后可重放同一回执。
            return RollbackOutcome(result, retest_error_code=exc.error_code)
        return RollbackOutcome(result, retest)

    def advance_verification(
        self, proposal_ref: str, *, scheduler_id: str, reviewer_id: str, period: timedelta,
        rollback_actor_id: str | None = None, rollback_authorization_ref: str | None = None,
    ) -> GainEvaluationOutcome | None:
        """调度入口。首次确定窗口，后续按持久化进度派发、回查及判定。"""
        record = self.proposal_store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        if record.status not in {ProposalStatus.CONFIRMED, ProposalStatus.EXPIRED}:
            if not self.verification.advance_cycles(proposal_ref, actor_id=scheduler_id, period=period):
                return None
        return self.evaluate_gain(
            proposal_ref, actor_id=reviewer_id, rollback_actor_id=rollback_actor_id,
            rollback_authorization_ref=rollback_authorization_ref,
        )

    def evaluate_gain(
        self, proposal_ref: str, *, actor_id: str,
        rollback_actor_id: str | None = None, rollback_authorization_ref: str | None = None,
    ) -> GainEvaluationOutcome:
        """供调度方在观察窗口结束后调用。自动撤销仍使用独立的执行授权。"""
        verdict = self.verification.evaluate_gain(proposal_ref, actor_id=actor_id)
        if not verdict.event.detail["rollback_required"]:
            return GainEvaluationOutcome(verdict)
        if rollback_authorization_ref is None:
            return GainEvaluationOutcome(verdict, rollback_error_code="ROLLBACK_AUTHORIZATION_REQUIRED")
        try:
            rollback = self.request_rollback(
                proposal_ref, actor_id=rollback_actor_id or actor_id,
                request_id=f"gain:{verdict.event.event_ref}", authorization_ref=rollback_authorization_ref,
            )
        except ProposalLifecycleError as exc:
            return GainEvaluationOutcome(verdict, rollback_error_code=exc.error_code)
        return GainEvaluationOutcome(verdict, rollback)

    def trace_run(self, run_id: str) -> EvolutionRunTrace | None:
        """可信宿主按来源运行回查提案及其最新审计链。"""
        log = self.run_log_store.get(run_id)
        proposals = self.proposal_store.list_for_run(run_id)
        if log is None and not proposals:
            return None

        refs = dict.fromkeys(
            ref
            for stage in (log.stages if log is not None else ())
            if stage.stage is StageName.EVOLVING
            for ref in stage.output_ref.split(",")
            if ref.startswith("proposal:")
        )
        available = {record.proposal_ref for record in proposals}
        traces: list[EvolutionProposalTrace] = []
        for record in proposals:
            archive = self.proposal_store.get_archive(record.proposal_ref)
            traces.append(EvolutionProposalTrace(
                record=archive.record if archive is not None else record,
                linked_in_run_log=record.proposal_ref in refs,
                archive_ref=archive.archive_ref if archive is not None else None,
            ))
        return EvolutionRunTrace(
            run_id=run_id,
            log=log,
            proposals=tuple(traces),
            unresolved_proposal_refs=tuple(ref for ref in refs if ref not in available),
        )

    def change_request_refs(self, run_id: str) -> list[dict[str, str]]:
        """按来源运行返回提案编号与标准库 status，供 R3 报告读取。"""
        return [
            {"id": record.proposal_ref, "status": record.standard_status}
            for record in self.proposal_store.list_for_run(run_id)
        ]

    def attribution_report(self, proposal_ref: str) -> dict[str, object]:
        """R5 异常归因数据出口（智能体组提供归因叙述与建议）。

        返回六项数据中的 B 侧可提供部分：
        ``phenomenon`` / ``evidence_chain`` / ``verification_plan`` /
        ``verification_result``；``root_causes`` / ``suggestions`` 由 A 侧归因提供，
        未提供时返回 ``None``（报告侧标记 ``awaiting_agent``，不生成虚构根因）。
        """
        record = self.proposal_store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        proposal = record.submission.proposal
        verification = verification_summary(record)  # 与管理端 API 共用同一复测摘要逻辑
        return {
            "proposal_ref": proposal_ref,
            "tested_system": record.submission.target_id,
            "phenomenon": [proposal.rationale],
            "evidence_chain": [
                {"evidence_id": evidence_id} for evidence_id in proposal.evidence_chain
            ],
            "root_causes": None,  # A 侧归因未接入 → awaiting_agent
            "suggestions": None,
            "verification_plan": {
                "recipe": proposal.verification_recipe,
                "expected_gain": proposal.expected_gain,
                "rollback_plan": proposal.rollback_plan,
            },
            "verification_result": verification,
        }

    def r5_material(
        self,
        proposal_ref: str,
        *,
        batch_id: str | None = None,
        task_id: str | None = None,
        root_causes: list[dict[str, object]] | None = None,
        suggestions: list[str] | None = None,
    ) -> dict[str, object]:
        """生成报告中心 ``agent_inputs`` 约定的 R5 智能体材料。

        - ``batch_id`` 是原异常评测批次（不是智能体 ``run_id``，也不是复测批次）；
          未显式传入时取运行日志的 ``original_batch``，仍取不到则报错，禁止猜测。
        - ``change_request_refs`` 取同一来源运行的全部提案编号与最新审议状态。
        - ``root_causes`` / ``suggestions`` 未传入时为 ``[]``，报告中心据此保留
          ``awaiting_agent``；材料补齐后由调用方传入数组整体替换。
        - 字段仅使用报告中心约定集合，不包含内部 ``proposal_ref`` 等扩展键；
          原始六项 R5 数据仍由 :meth:`attribution_report` 提供。
        """
        record = self.proposal_store.get(proposal_ref)
        if record is None:
            raise ProposalLifecycleError("PROPOSAL_NOT_FOUND", "找不到指定提案")
        log = self.run_log_store.get(record.submission.run_id)
        original = log.original_batch if log is not None else None
        resolved_batch = batch_id or (original.batch_id if original is not None else None)
        if not resolved_batch:
            raise ValueError("R5 材料需要原异常评测批次 batch_id")
        resolved_task = task_id or (original.task_id if original is not None else None)
        report = self.attribution_report(proposal_ref)
        material: dict[str, object] = {
            "batch_id": resolved_batch,
            "change_request_refs": self.change_request_refs(record.submission.run_id),
            "root_causes": list(root_causes or []),
            "suggestions": list(suggestions or []),
            "verification_plan": report["verification_plan"],
            "verification_result": report["verification_result"],
        }
        if resolved_task:
            material["task_id"] = resolved_task
        return material

    def close(self) -> None:
        self._resources.close()

    def __enter__(self) -> EvolutionRuntime:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
