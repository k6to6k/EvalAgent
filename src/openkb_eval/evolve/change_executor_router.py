"""三类变更对象执行器的路由分发器。

``ChangeExecutorRouter`` 实现 :class:`ChangeExecutor` 协议，按 ``target_component``
把实施 / 撤销请求路由到对应的具体执行器（阈值 / 红队库 / 裁判）。

路由键 = ``target_component``：三个执行器各自绑定唯一 ``component``
（``target`` / ``redteam`` / ``judge``），而 ``ImplementationRequest`` 与
``RollbackRequest`` 都携带 ``target_component``，可稳定路由。注意：请求层的
``target_component`` 是**三类变更对象组件名**（由 ``proposal_type`` 经
:func:`openkb_eval.agent_core.models.change_component` 归一化而来），不是业务层的
``ChangeProposal.target_component``（如 ``hnu_grad.retrieval``）——后者只作展示，
不参与路由。``proposal_type`` 四类到变更对象的归属：
    - ``target_data`` → 红队库入库（``redteam``）
    - ``retrieval_config`` → 检索配置（``retrieval``，改检索配置 JSON）
    - ``extraction_config`` → 阈值调整（``target``，改指标目标线）
    - ``prompt_config`` → 裁判重校准（``judge``）

宿主（:class:`EvolutionRuntime`）只与 ``ChangeExecutor`` 协议交互，不感知
具体执行器个数与存储位置。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, TYPE_CHECKING

from openkb_eval.evolve.change_executor import ChangeExecutor
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationReceipt, ImplementationRequest, ProposalLifecycleError, RollbackReceipt,
    RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission

if TYPE_CHECKING:
    from openkb_eval.evolve.evolution_runtime import EvolutionRuntime


class ChangeExecutorRouter:
    """按 ``target_component`` 分发到注册的执行器。"""

    def __init__(self) -> None:
        self._executors: dict[str, ChangeExecutor] = {}

    def register(self, component: str, executor: ChangeExecutor) -> None:
        """注册一个执行器，绑定其 ``target_component``。"""
        if not component or not component.strip():
            raise ValueError("执行器组件名不能为空")
        self._executors[component] = executor

    def _resolve(self, component: str) -> ChangeExecutor:
        executor = self._executors.get(component)
        if executor is None:
            raise ProposalLifecycleError(
                "CONFIG_EXECUTOR_MISSING", f"未注册组件 {component} 的变更执行器"
            )
        return executor

    # -- ChangeExecutor 协议 ----------------------------------------------

    def apply(
        self, request: ImplementationRequest, source: ProposalSubmission, *,
        expected_version: str | None = None,
    ) -> None:
        self._resolve(request.target_component).apply(
            request, source, expected_version=expected_version,
        )

    def lookup_implementation(
        self, request: ImplementationRequest,
    ) -> ImplementationReceipt | None:
        return self._resolve(request.target_component).lookup_implementation(request)

    def execute_rollback(self, request: RollbackRequest) -> RollbackReceipt:
        return self._resolve(request.target_component).execute_rollback(request)

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None:
        return self._resolve(request.target_component).lookup_rollback(request)

    def current_version(self, request: ImplementationRequest) -> str:
        """Read the bound target's current state digest for recovery checks."""
        return self._resolve(request.target_component).current_version()

    def validate_recorded_implementation(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: Any,
    ) -> None:
        """Verify a historical receipt without writing the target."""
        executor = self._resolve(request.target_component)
        validator = getattr(executor, "validate_recorded_implementation", None)
        if not callable(validator):
            raise ProposalLifecycleError(
                "RECOVERY_PAYLOAD_VALIDATOR_MISSING",
                "该执行器不支持历史参数与原回执的独立核对",
            )
        validator(request, source, receipt)


def rollback_dispatcher_for(runtime: "EvolutionRuntime") -> Any:
    """把 ``EvolutionRuntime`` 适配为管理端 ``RollbackDispatcher`` 纯函数。

    管理端 ``ManagementService`` 的 ``rollback_dispatcher`` 签名为
    ``(actor, proposal_ref, request_id) -> run_code | None``。本适配器把该纯
    函数调用转发给 ``runtime.request_rollback``，后者从提案库读出已生效版本、
    经 ``ChangeExecutorRouter`` 完成真实撤销，返回回执编号（``receipt_ref``）
    作为 ``run_code``。撤销未产生回执时返回 ``None``（管理端据此标 503 待重查）。
    """
    def dispatch(actor: str, proposal_ref: str, request_id: str) -> str | None:
        outcome = runtime.request_rollback(
            proposal_ref, actor_id=actor, request_id=request_id,
            authorization_ref=f"change-request:{proposal_ref}",
        )
        event = outcome.rollback.event
        detail = event.detail or {}
        receipt = detail.get("receipt") or {}
        return receipt.get("receipt_ref") or request_id

    return dispatch


def build_change_executor_router(
    *,
    target_id: str,
    metric_target_db: str | Path | None = None,
    redteam_dir: str | Path | None = None,
    calibration_path: str | Path | None = None,
    retrieval_config_path: str | Path | None = None,
) -> ChangeExecutorRouter:
    """按提供的真实存储路径构建并注册执行器的路由。

    每个路径缺失时跳过对应执行器（不注册）；运行时请求未注册组件会抛
    ``CONFIG_EXECUTOR_MISSING``。执行器组件名固定：
        - 阈值调整 → ``target``（:class:`MetricTargetExecutor`，改指标目标线）
        - 红队库入库 → ``redteam``（:class:`RedTeamLibraryExecutor`）
        - 裁判重校准 → ``judge``（:class:`JudgeCalibrationExecutor`）
        - 检索配置 → ``retrieval``（:class:`RetrievalConfigExecutor`，改检索配置 JSON）

    ``target_id`` 为被测系统标识（``system_code``），执行器据此定位各自绑定对象；
    ``metric_target_db`` 为共享库 SQLite 路径（含 ``metric_target`` / ``system`` 表）。
    """
    router = ChangeExecutorRouter()
    if metric_target_db is not None:
        from openkb_eval.evolve.metric_target_executor import MetricTargetExecutor

        router.register(
            "target",
            MetricTargetExecutor(metric_target_db, target_id=target_id, component="target"),
        )
    if redteam_dir is not None:
        from openkb_eval.evolve.redteam_library_executor import RedTeamLibraryExecutor

        router.register("redteam", RedTeamLibraryExecutor(redteam_dir, target_id=target_id, component="redteam"))
    if calibration_path is not None:
        from openkb_eval.evolve.judge_calibration_executor import JudgeCalibrationExecutor

        router.register("judge", JudgeCalibrationExecutor(calibration_path, target_id=target_id, component="judge"))
    if retrieval_config_path is not None:
        from openkb_eval.evolve.retrieval_config_executor import RetrievalConfigExecutor

        router.register(
            "retrieval",
            RetrievalConfigExecutor(retrieval_config_path, target_id=target_id, component="retrieval"),
        )
    return router


__all__ = ["ChangeExecutorRouter", "build_change_executor_router", "rollback_dispatcher_for"]
