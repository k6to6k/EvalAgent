"""Agent 运行主控（统一入口）。

依据 v3.0 第 0 周交付项与 §1.1：
- 有统一入口，能创建一次 ``AgentRun`` 并管理阶段执行顺序；
- 五阶段有明确的调用入口与输入输出约定；
- 运行上下文在各阶段传递 ``Incident``、计划、证据、归因与提案；
- 记录当前阶段、运行结果、异常与终态；
- 预留统一的 LLM 调用计数与预算检查机制（本类只调用 ``BudgetLedger``，不含具体策略）。

设计取舍：
- 主控**不含**任何业务判断，也不修改阶段内部产物；
- 阶段返回的 ``terminal_state`` 由主控统一裁决，避免多处写终态（§7.2）；
- 异常一律转成明确终态并留痕，不允许把失败折叠成 ``COMPLETED``（§7.9）。

装配校验：构造时同时检查「缺阶段」和「多出未知阶段」——后者曾被发现会被静默忽略，
导致某个自定义阶段的产物悄悄不参与运行。阶段名取自实例的 ``name``（``StageName`` 枚举），
不依赖 ``run()`` 的返回值。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from openkb_eval.agent_core.agent_settings import AgentSettings
from openkb_eval.agent_core.errors import AgentErrorKind, EvolveError, OpenKBError
from openkb_eval.agent_core.models import (
    AgentRunLog,
    AgentRunTerminalState,
    AttributionStatus,
    OriginalReportBatch,
    PerceptionResult,
    RunSources,
    StageName,
    StageRecord,
    TriggerLevel,
)
from openkb_eval.agent_core.persistence import InMemoryRunLogStore, RunLogStore
from openkb_eval.evolve.context import BudgetLedger, RoundRecord, RunContext, utcnow
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.evolve.runlog import RunLogWriter, build_run_log, capture_perception
from openkb_eval.evolve.stages.base import Stage, StageOutcome


def _has_valid_check(checks: Sequence[str]) -> bool:
    """A2-3：当前归因是否提出至少一条有效的结构化补查任务（含 check_id + target）。

    旧自由文本 / 非法 JSON / 空泛建议不算有效任务；A2-2 的 assign_check_ids 已把它们
    移除，这里再做一次确定性判定，保证「无有效补查任务不得继续循环」。
    """
    for raw in checks or ():
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict) and obj.get("check_id") and obj.get("target"):
            return True
    return False


if TYPE_CHECKING:
    from openkb_eval.evolve.shared_input import SharedBatch


@dataclass
class AgentRunResult:
    """一次运行的结果。``log`` 已写入存储并回读校验。"""

    log: AgentRunLog
    context: RunContext
    stage_outcomes: list[StageOutcome] = field(default_factory=list)
    error: dict[str, object] | None = None
    shared_input: SharedBatch | None = None


class EvalAgentRunner:
    """EvalAgent 运行主控。"""

    #: 阶段执行顺序（v3.0 §1.1.1）
    STAGE_ORDER: tuple[StageName, ...] = (
        StageName.PERCEIVING,
        StageName.PLANNING,
        StageName.ACTING,
        StageName.ATTRIBUTING,
        StageName.EVOLVING,
    )

    def __init__(
        self,
        stages: Sequence[Stage],
        *,
        store: RunLogStore | None = None,
        llm_call_limit: int | None = None,
        rules_version: str = "",
        max_rounds: int = 1,
        token_budget: int | None = None,
        warn_ratio: float | None = None,
        plan_validation_limit: int | None = None,
        is_mock: bool = True,
        catalog_snapshot: DatasetCatalogSnapshot | None = None,
        settings: AgentSettings | None = None,
        sources: RunSources | None = None,
        perception_only: bool = False,
        stage_observer: Callable[[StageName, int], None] | None = None,
    ) -> None:
        self._stages: dict[StageName, Stage] = {stage.name: stage for stage in stages}
        # 可选的阶段观察回调：每个阶段执行前调用（参数为阶段名与当前轮次），
        # 供宿主（如预览服务）把「当前进行到哪个阶段」实时回传给前端进度条。
        self.stage_observer = stage_observer
        # 整轮性质由主控声明：感知阶段据此决定「真实命中是否必须持久化」
        if perception_only and (max_rounds != 1 or StageName.PERCEIVING not in self._stages):
            raise ValueError("仅感知运行必须装配感知阶段且限制为一轮")
        self.perception_only = perception_only
        self.sources = sources
        self.is_mock = is_mock
        if not self._stages:
            raise ValueError("缺少阶段实现: 至少需要装配一个阶段")
        unknown = [str(name) for name in self._stages if name not in self.STAGE_ORDER]
        if unknown:
            raise ValueError(f"存在不在 STAGE_ORDER 中的阶段，不会被调度: {unknown}")
        self.store = store if store is not None else InMemoryRunLogStore()
        self.writer = RunLogWriter(self.store)
        # 三态：None = 运行时按触发级别默认解析；0 = 明确不限；>0 = 硬上限
        if llm_call_limit is not None and llm_call_limit < 0:
            raise ValueError("llm_call_limit 不得为负")
        self.llm_call_limit: int | None = llm_call_limit
        self.rules_version = rules_version
        if max_rounds < 1:
            raise ValueError("max_rounds 不得小于 1")
        self.max_rounds = max_rounds
        if token_budget is not None and token_budget < 0:
            raise ValueError("token_budget 不得为负")
        if warn_ratio is not None and not 0 < warn_ratio <= 1:
            raise ValueError("warn_ratio 必须在 (0, 1] 之间")
        if plan_validation_limit is not None and plan_validation_limit < 0:
            raise ValueError("plan_validation_limit 不得为负")
        # 预算相关参数保持「未传即 None」，运行时再与配置文件合并，
        # 避免构造默认值反向覆盖 YAML（否则配置永远读不到）。
        self.token_budget = token_budget
        self.warn_ratio = warn_ratio
        self.plan_validation_limit = plan_validation_limit
        #: 可选的配置来源；给了就按「显式传参 > 配置 > 级别默认」解析上限
        self.settings = settings
        # §7.14 运行启动准备：目录快照由控制器加载后注入，五阶段只读。
        self.catalog_snapshot = catalog_snapshot

    # -- 主流程 -----------------------------------------------------------

    def _resolve_budget_value(self, explicit: Any, attr: str, fallback: Any) -> Any:
        """预算子项三级解析：显式传参 > 配置 > 内置默认。

        只有 ``None`` 才表示「未指定」；``0`` 是有效值（如 token 软预算 0 = 不设）。
        """
        if explicit is not None:
            return explicit
        if self.settings is not None:
            return getattr(self.settings.budget, attr)
        return fallback

    def run(
        self,
        *,
        run_id: str,
        target_id: str,
        trigger_level: TriggerLevel = TriggerLevel.T2,
        trigger_source: str = "manual",
        original_batch: OriginalReportBatch | None = None,
    ) -> AgentRunResult:
        # T0 是零评测侧 LLM 级别（§1.3.1 不启动完整诊断闭环）。三态里没有合法取值——
        # 配 0 会变成「不限」，配正数等于允许调用，因此这里强制归零，并额外挂
        # ``zero_llm`` 闸门，保证任何 LLM 调用在发请求前被拒。
        t0_zero_llm = trigger_level is TriggerLevel.T0
        if t0_zero_llm:
            resolved_limit = 0
            resolved_token_budget = 0
            resolved_warn_ratio = 0.9
            resolved_plan_limit = 0
        else:
            # 三态解析：显式传参（非 None）优先；否则查配置；再否则按触发级别默认。
            # 构造方没给 settings 时按「内置默认」处理，而不是回落 0——0 是「明确不限」，
            # 会让未接配置的调用点静默失去预算保护。
            if self.llm_call_limit is not None:
                resolved_limit = self.llm_call_limit
            else:
                settings = self.settings if self.settings is not None else AgentSettings()
                resolved_limit = settings.resolve_call_limit(trigger_level.value)
            resolved_token_budget = self._resolve_budget_value(
                self.token_budget, "token_budget", 0
            )
            resolved_warn_ratio = self._resolve_budget_value(
                self.warn_ratio, "warn_ratio", 0.9
            )
            resolved_plan_limit = self._resolve_budget_value(
                self.plan_validation_limit, "plan_validation_limit", 2
            )
        ctx = RunContext(
            run_id=run_id,
            target_id=target_id,
            trigger_level=trigger_level,
            trigger_source=trigger_source,
            trigger_time=utcnow(),
            budget=BudgetLedger(
                llm_call_limit=resolved_limit,
                token_budget=resolved_token_budget,
                warn_ratio=resolved_warn_ratio,
                plan_validation_limit=resolved_plan_limit,
                zero_llm=t0_zero_llm,
            ),
            is_mock=self.is_mock,
            sources=self.sources,
            dataset_catalog_snapshot=self.catalog_snapshot,
            original_batch=original_batch.model_copy(deep=True) if original_batch else None,
            max_rounds=self.max_rounds,
        )

        records: list[StageRecord] = []
        outcomes: list[StageOutcome] = []
        terminal: AgentRunTerminalState | None = None
        scope = ""
        error_info: dict[str, object] | None = None
        captured_perception: PerceptionResult | None = None

        # T0 只做确定性快测，不启动完整诊断闭环（§1.3.1）。这里直接以 NOT_SUPPORTED
        # 收敛，而不是「跑起来再被预算拦住」——后者会把「级别本就不该跑」误记成
        # BUDGET_EXCEEDED，让审计误判为预算配置问题。
        if t0_zero_llm:
            ctx.add_note(
                StageName.PLANNING.value,
                "T0 触发级别不启动完整诊断闭环",
                error_code="LEVEL_NOT_SUPPORTED",
                stopped=True,
            )
            ctx.completed_scope = ""
            return self._finish(
                ctx, records, outcomes, AgentRunTerminalState.NOT_SUPPORTED, "", None,
                captured_perception,
            )

        if self.max_rounds == 1:
            # 单轮路径：按「感知→规划→行动→归因→进化」顺序执行；只跑已装配的阶段
            for stage_name in self.STAGE_ORDER:
                stage = self._stages.get(stage_name)
                if stage is None:
                    continue
                outcome, rec, err = self._execute_stage(stage, ctx)
                outcomes.append(outcome)
                records.append(rec)
                if err is not None:
                    error_info = err
                # 感知结果单独冻结一份，与 ctx 解耦（B/qjh 口径：日志不再依赖可变对象）
                if stage_name is StageName.PERCEIVING and ctx.perception is not None:
                    captured_perception = ctx.perception.model_copy(deep=True)
                scope = f"{scope}/{stage_name.value}" if scope else stage_name.value

                if outcome.should_stop:
                    terminal = outcome.terminal_state
                    ctx.add_note(stage_name.value, outcome.message, stopped=True)
                    ctx.completed_scope = scope
                    if terminal is AgentRunTerminalState.ABORTED and error_info is not None:
                        # error_info 自带 message 键，与 add_note 的 message 参数同名，
                        # 直接展开会抛 TypeError 并掩盖真实的异常原因，故改挂到 detail 下。
                        ctx.add_note(
                            stage_name.value,
                            "运行因异常中止",
                            error_code=error_info.get("error_code"),
                            error_detail=error_info,
                        )
                    break

                if self.perception_only and stage_name is StageName.PERCEIVING:
                    break

                # 单轮路径下的回边信号：归因说「本轮无结论」时，不启动进化阶段。
                # 进进化阶段只会因缺少归因产物而 ABORTED，把真实原因（证据不足/
                # 结构非法）掩盖成「运行中止」。是否终止由 Runner 裁决为证据不足。
                if outcome.signals_replan:
                    attributed_ok = (
                        ctx.attribution_output is not None
                        and ctx.attribution_output.attribution.status
                        is AttributionStatus.SUFFICIENT_EVIDENCE
                    )
                    if not attributed_ok:
                        ctx.add_note(
                            stage_name.value,
                            "归因未形成结论，无提案可进化，本次运行以证据不足收敛",
                            skipped_evolution=True,
                        )
                        ctx.completed_scope = scope
                        terminal = AgentRunTerminalState.INSUFFICIENT_EVIDENCE
                        break
        else:
            terminal, scope, error_info = self._run_multi_round(ctx, records, outcomes)

        if terminal is None:
            terminal = AgentRunTerminalState.COMPLETED
            ctx.completed_scope = scope

        return self._finish(
            ctx, records, outcomes, terminal, ctx.completed_scope, error_info,
            captured_perception,
        )

    def _finish(
        self,
        ctx: RunContext,
        records: list[StageRecord],
        outcomes: list[StageOutcome],
        terminal: AgentRunTerminalState,
        scope: str,
        error_info: dict[str, object] | None,
        captured_perception: PerceptionResult | None,
    ) -> AgentRunResult:
        """统一收尾：写终态 → 构造 RunLog → 持久化并回读校验。"""
        ctx.terminal_state = terminal
        ctx.completed_scope = scope
        log = build_run_log(
            replace(ctx, perception=captured_perception),
            records,
            terminal_state=terminal,
            completed_scope=scope,
            rules_version=self.rules_version,
        )
        persisted = self.writer.write(log)
        return AgentRunResult(log=persisted, context=ctx, stage_outcomes=outcomes, error=error_info)

    # -- 多轮循环 ---------------------------------------------------------

    def _run_multi_round(
        self,
        ctx: RunContext,
        records: list[StageRecord],
        outcomes: list[StageOutcome],
    ) -> tuple[AgentRunTerminalState | None, str, dict[str, object] | None]:
        """多轮诊断循环：每轮「感知→规划→行动→归因」，最后进化收尾。

        **每轮重新感知**：多轮诊断的目的是在证据不足时补查，补查基于的是当下的指标状态，
        复用上一轮感知结果会让后续计划建立在过期数据上。感知幂等键按轮区分
        （``{run_id}::r{round}``），否则事件存储会把第 2 轮判定为重放并交回上一轮事件。

        回边信号（方案 A 占位）：以归因阶段返回 ``status == "INSUFFICIENT_EVIDENCE"`` 作为
        「需要继续取证」的锚点；真实智能回边在 Attribution 完善（第 5 周）后接入。
        循环受 ``max_rounds`` 与预算双重约束。
        """
        terminal: AgentRunTerminalState | None = None
        scope = ""
        error_info: dict[str, object] | None = None

        required = [name for name in self.STAGE_ORDER if name is not StageName.EVOLVING]
        missing = [name.value for name in required if name not in self._stages]
        if missing:
            raise ValueError(f"多轮诊断循环缺少阶段实现: {missing}")

        perceiving = self._stages[StageName.PERCEIVING]
        planning = self._stages[StageName.PLANNING]
        acting = self._stages[StageName.ACTING]
        attributing = self._stages[StageName.ATTRIBUTING]

        for round_no in range(1, self.max_rounds + 1):
            ctx.round = round_no
            ctx.perception_key = f"{ctx.run_id}::r{round_no}"
            round_scope = ""

            # 1. 感知（每轮）
            for stage, name in (
                (perceiving, StageName.PERCEIVING),
                (planning, StageName.PLANNING),
                (acting, StageName.ACTING),
                (attributing, StageName.ATTRIBUTING),
            ):
                outcome, rec, err = self._execute_stage(stage, ctx)
                outcomes.append(outcome)
                records.append(rec)
                round_scope = f"{round_scope}/{name.value}"
                if err is not None:
                    error_info = err
                # 每轮重新感知：保留最近一次成功交接的快照供 RunLog 使用。
                if name is StageName.PERCEIVING and ctx.perception is not None:
                    captured_perception = ctx.perception.model_copy(deep=True)
                # 阶段给出确定终态（感知无劣化、规划中止等）→ 立即终止整次运行。
                # 回边信号不走这条路径：归因只设 signals_replan，不设 terminal_state。
                if outcome.should_stop:
                    terminal = outcome.terminal_state
                    ctx.completed_scope = round_scope
                    ctx.add_note(name.value, outcome.message, stopped=True)
                    return terminal, round_scope, error_info

            # 回边判定：**归因只给信号，停不停由 Runner 决定**。
            need_replan = outcome.signals_replan
            evidence_ids = tuple(sorted(ctx.evidence_ids()))
            evidence_digest = ctx.evidence_digest()
            # A2-3：证据增量跨轮比较（当前运行所有历史轮次），不再仅比较相邻两轮。
            evidence_delta = ctx.build_evidence_delta()
            evidence_updated = evidence_delta["evidence_updated"]
            # 上一轮的补查项是否被本轮真的去查了（第 1 轮无历史 → 视为满足）。
            prev_checks = ctx.history[-1].proposed_checks if ctx.history else ()
            checks_addressed = ctx.checks_addressed(prev_checks)
            current_output = ctx.attribution_output
            proposed_checks = (
                tuple(current_output.attribution.proposed_checks)
                if current_output is not None
                else ()
            )
            has_valid_checks = _has_valid_check(proposed_checks)
            ctx.history.append(
                RoundRecord(
                    round=round_no,
                    plan_ref=(ctx.recipe.recipe_id if ctx.recipe else ""),
                    evidence_count=len(ctx.evidence),
                    evidence_ids=evidence_ids,
                    evidence_digest=evidence_digest,
                    attribution_status=outcome.status,
                    proposed_checks=proposed_checks,
                    need_replan=need_replan,
                    recipe=ctx.recipe,
                    action_report=ctx.action_report,
                    attribution_output=ctx.attribution_output,
                )
            )

            if not need_replan:
                scope = round_scope
                # 归因是否真的得出结论：只有得出结论才进进化阶段。
                # 「归因输出结构非法 / 未通过校验」也会发 signals_replan，
                # 但此时没有可进化的提案，进进化阶段只会得到 ABORTED。
                attributed_ok = (
                    ctx.attribution_output is not None
                    and ctx.attribution_output.attribution.status
                    is AttributionStatus.SUFFICIENT_EVIDENCE
                )
                if not attributed_ok:
                    # 归因未形成结论：本次循环以证据不足收敛，不再进进化阶段
                    ctx.add_note(
                        StageName.ATTRIBUTING.value,
                        "归因未形成结论，无提案可进化，本次运行以证据不足收敛",
                        skipped_evolution=True,
                    )
                    ctx.completed_scope = scope
                    return AgentRunTerminalState.INSUFFICIENT_EVIDENCE, scope, error_info
                break
            # A2-3：证据不足但没有有效补查任务 → 不得因单纯证据不足继续循环。
            # （覆盖「归因结构非法」与「降级后的自由文本 proposed_checks」两类
            #   无有效补查方向的回边信号。）
            if not has_valid_checks:
                ctx.add_note(
                    StageName.ATTRIBUTING.value,
                    "证据不足且未提出有效补查任务，停止继续取证",
                    no_valid_check=True,
                    evidence_updated=evidence_updated,
                    checks_addressed=checks_addressed,
                )
                ctx.completed_scope = round_scope
                return AgentRunTerminalState.INSUFFICIENT_EVIDENCE, round_scope, error_info
            # A2-3：存在有效补查任务 → 预算/轮次允许时继续下一轮。
            # evidence_updated=False 不再单独作为终止条件（可能仍有其他合法调查方向）。
            ctx.add_note(
                StageName.ATTRIBUTING.value,
                f"证据不足，存在有效补查任务，进入第 {round_no + 1} 轮继续取证",
                replan=True,
                evidence_updated=evidence_updated,
                checks_addressed=checks_addressed,
                new_evidence_refs=evidence_delta["new_evidence_refs"],
                duplicate_evidence_refs=evidence_delta["duplicate_evidence_refs"],
            )
            scope = round_scope
        else:
            # 循环正常结束（未 break）：达到 max_rounds 仍证据不足，收敛为证据不足终态
            terminal = AgentRunTerminalState.INSUFFICIENT_EVIDENCE
            ctx.completed_scope = scope
            return terminal, scope, error_info

        # 3. 进化收尾（循环在上方只在「归因得出了结论」时才会 break 到这里）
        evolving = self._stages[StageName.EVOLVING]
        outcome, rec, err = self._execute_stage(evolving, ctx)
        outcomes.append(outcome)
        records.append(rec)
        scope = f"{scope}/{StageName.EVOLVING.value}"
        if err is not None:
            error_info = err
        if outcome.should_stop:
            terminal = outcome.terminal_state
            ctx.completed_scope = scope
            ctx.add_note(StageName.EVOLVING.value, outcome.message, stopped=True)
            return terminal, scope, error_info

        ctx.completed_scope = scope
        return terminal, scope, error_info

    # -- 单阶段执行（抽公共逻辑） -------------------------------------

    def _execute_stage(
        self, stage: Stage, ctx: RunContext
    ) -> tuple[StageOutcome, StageRecord, dict[str, object] | None]:
        stage_name = stage.name
        started = utcnow()
        llm_before = ctx.budget.llm_calls
        probe_before = ctx.budget.probe_calls
        input_ref = _input_ref(stage_name, ctx)
        error_info: dict[str, object] | None = None

        # 阶段内产物按轮隔离（DECIDED-03）：进入本轮时清空上一轮的阶段产物，
        # 否则本轮某阶段失败时，``ctx.recipe`` / ``action_report`` / ``attribution_output``
        # 仍是上一轮的对象，``RoundRecord`` 会记录错误归属。
        # 感知产物（``ctx.incident`` / ``ctx.perception``）不在此列——感知本身每轮重写。
        if getattr(ctx, "round", 0) > 1:
            self._clear_round_products(stage_name, ctx)

        try:
            if self.stage_observer is not None:
                self.stage_observer(stage_name, getattr(ctx, "round", 1))
            outcome = stage.run(ctx)
            # B（qjh）的感知结果冻结：在阶段产出后立即捕获，任何后续阶段都不能覆盖。
            capture_perception(ctx, outcome)
        except EvolveError as exc:
            outcome = self._failure_outcome(stage, exc, ctx)
            error_info = exc.to_dict()
        except OpenKBError as exc:
            kind = getattr(exc, "kind", None)
            outcome = StageOutcome(
                stage=stage_name,
                status="REJECTED",
                terminal_state=(
                    _terminal_for_kind(kind)
                    if isinstance(kind, AgentErrorKind)
                    else AgentRunTerminalState.ABORTED
                ),
                message=exc.message,
            )
            error_info = exc.to_dict()
            # D-3 方案 B：拒绝原因保留为可见备注（message 白名单见 RunLogNote 投影）。
            ctx.add_note(
                stage_name.value,
                "阶段执行被拒绝",
                error_code=exc.error_code,
                error_type=type(exc).__name__,
            )
        except Exception as exc:
            ctx.add_note(stage_name.value, "阶段发生未预期异常",
                         error_type=type(exc).__name__)
            outcome = StageOutcome(
                stage=stage_name,
                status="ABORTED",
                terminal_state=AgentRunTerminalState.ABORTED,
                message=f"未预期异常: {type(exc).__name__}",
            )
            error_info = {"message": repr(exc), "type": type(exc).__name__}

        # 预算告警出口：阶段结束后取走 pending，转成带 error_code 的备注。
        # 必须带 error_code——runlog 的备注投影只保留带码/带类型/stopped 的条目，
        # 纯文字会被整条丢弃（见 runlog._log_notes）。
        for warning in ctx.budget.drain_warnings():
            ctx.add_note(
                stage_name.value,
                _budget_warning_message(warning),
                error_code=str(warning.get("code", "BUDGET_WARNING")),
                **{k: v for k, v in warning.items() if k != "code"},
            )

        ended = utcnow()
        record = StageRecord(
            stage=stage_name,
            executor=stage.executor,
            status=outcome.status,
            phase_status=("OK" if outcome.terminal_state is None else outcome.terminal_state.value),
            started_at=started,
            ended_at=ended,
            input_ref=input_ref,
            output_ref=_output_ref(stage_name, ctx),
            llm_calls=ctx.budget.llm_calls - llm_before,
            probe_calls=ctx.budget.probe_calls - probe_before,
            round=ctx.round,
        )
        return outcome, record, error_info

    # -- 内部 -------------------------------------------------------------

    @staticmethod
    def _clear_round_products(stage_name: StageName, ctx: RunContext) -> None:
        """清空即将被本阶段写入的产物，避免上一轮对象被本轮误当作自有产物。"""
        if stage_name is StageName.PLANNING:
            ctx.recipe = None
        elif stage_name is StageName.ACTING:
            ctx.action_report = None
        elif stage_name is StageName.ATTRIBUTING:
            ctx.attribution_output = None

    @staticmethod
    def _failure_outcome(stage: Stage, exc: EvolveError, ctx: RunContext) -> StageOutcome:
        terminal = _terminal_for_kind(exc.kind)
        ctx.add_note(stage.name.value, exc.message, error_code=exc.error_code,
                     error_type=type(exc).__name__)
        return StageOutcome(
            stage=stage.name,
            status="FAILED",
            terminal_state=terminal,
            message=exc.message,
        )


#: 错误类别 → 运行终态（§7.2：终态只由主控裁决）。
#: ``LLM_CALL_FAILED`` 是「模型调用失败」而非「预算耗尽」，归 ``ABORTED``；
#: ``LLM_OUTPUT_INVALID`` 在规划阶段由阶段自己转换为 ``PLAN_FAILED``，
#: 能冒泡到主控的只可能是非计划类节点（如归因），故归 ``ABORTED``。
_TERMINAL_BY_KIND: dict[AgentErrorKind, AgentRunTerminalState] = {
    AgentErrorKind.LLM_BUDGET_EXCEEDED: AgentRunTerminalState.BUDGET_EXCEEDED,
    AgentErrorKind.PLAN_VALIDATION_FAILED: AgentRunTerminalState.PLAN_FAILED,
    AgentErrorKind.EVIDENCE_INSUFFICIENT: AgentRunTerminalState.INSUFFICIENT_EVIDENCE,
    AgentErrorKind.CAPABILITY_NEGOTIATION_FAILED: AgentRunTerminalState.NOT_SUPPORTED,
    AgentErrorKind.CLEANUP_FAILED: AgentRunTerminalState.ABORTED,
    AgentErrorKind.LLM_CALL_FAILED: AgentRunTerminalState.ABORTED,
    AgentErrorKind.LLM_OUTPUT_INVALID: AgentRunTerminalState.ABORTED,
    AgentErrorKind.TOOL_CALL_REJECTED: AgentRunTerminalState.PLAN_FAILED,
}


def _terminal_for_kind(kind: AgentErrorKind) -> AgentRunTerminalState:
    return _TERMINAL_BY_KIND.get(kind, AgentRunTerminalState.ABORTED)


def _budget_warning_message(warning: dict[str, object]) -> str:
    """把预算告警映射为日志白名单里的固定短语。"""
    code = warning.get("code")
    if code == "LLM_BUDGET_WARNING":
        return "本循环 LLM 调用已达警示线"
    if code == "TOKEN_BUDGET_WARNING":
        return "token 成本已达软预算"
    return ""


def _input_ref(stage_name: StageName, ctx: RunContext) -> str:
    return {
        StageName.PERCEIVING: f"trigger:{ctx.trigger_source}",
        StageName.PLANNING: f"incident:{ctx.incident.incident_id}" if ctx.incident else "",
        StageName.ACTING: f"recipe:{ctx.recipe.recipe_id}" if ctx.recipe else "",
        StageName.ATTRIBUTING: (f"recipe:{ctx.recipe.recipe_id}" if ctx.recipe else ""),
        StageName.EVOLVING: (
            f"attribution:{ctx.attribution_output.attribution.attribution_id}"
            if ctx.attribution_output
            else ""
        ),
    }[stage_name]


def _output_ref(stage_name: StageName, ctx: RunContext) -> str:
    if stage_name is StageName.PERCEIVING:
        return f"incident:{ctx.incident.incident_id}" if ctx.incident else "none"
    if stage_name is StageName.PLANNING:
        return f"recipe:{ctx.recipe.recipe_id}" if ctx.recipe else "none"
    if stage_name is StageName.ACTING:
        count = len(ctx.evidence)
        return f"evidence:{count}"
    if stage_name is StageName.ATTRIBUTING:
        return (
            f"proposals:{len(ctx.attribution_output.change_proposals)}"
            if ctx.attribution_output
            else "none"
        )
    return ",".join(ctx.proposal_refs.values()) or f"queued:{len(ctx.proposal_statuses)}"


__all__ = ["AgentRunResult", "EvalAgentRunner"]
