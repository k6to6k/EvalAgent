"""运行上下文与预算账本。

依据：
- v3.0 §1.1.2 / §3.6.2：LLM 预算按**一次实际 LLM API 调用**计数，本循环累计，
  达到上限停止新增 LLM 动作；达到 90% 警示（§7.8.4）。
- v3.0 §8.4.4：计划校验重试、工具重试与全循环 LLM 预算**分别计数**，不得混为一个参数。
- v3.0 §7.8.4：Token 用量可作成本统计字段，但不得代替 LLM API 调用数。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from openkb_eval.agent_core.errors import LLMBudgetExceeded
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.agent_core.models import (
    ActionBatchLink,
    ActionReport,
    AgentRunTerminalState,
    AttributionOutput,
    ChangeProposal,
    EvalRecipe,
    EvidenceRef,
    Incident,
    OriginalReportBatch,
    PerceptionResult,
    RunSources,
    StepStatus,
    TriggerLevel,
)


class BudgetLedger:
    """预算账本：三个计数器相互独立（v3.0 §8.4.4）。

    - ``llm_calls``        全循环 LLM API 调用（含重新规划），唯一会触发停止的计数器
    - ``plan_validations`` 计划校验重试（受控纠正）
    - ``tool_retries``     工具重试

    调用上限三态（DECIDED-08：按次数计）：
    ``None`` = 不设上限（由调用方先按触发级别解析成具体值，通常不会传 None）；
    ``0`` = 明确不限；``>0`` = 硬上限。Token 只做统计，不参与限额判定。
    """

    def __init__(
        self, llm_call_limit: int = 0, plan_validation_limit: int = 2, token_budget: int = 0,
        *, warn_ratio: float = 0.9, zero_llm: bool = False,
    ) -> None:
        if llm_call_limit < 0:
            raise ValueError("llm_call_limit 不得为负")
        if token_budget < 0:
            raise ValueError("token_budget 不得为负")
        if not 0 < warn_ratio <= 1:
            raise ValueError("warn_ratio 必须在 (0, 1] 之间")
        #: T0 等「零评测侧 LLM」级别：任何 LLM 调用都直接拒绝。
        #: 不能用 ``llm_call_limit=0`` 表达——在该三态里 0 是「明确不限」。
        self.zero_llm = zero_llm
        self.llm_call_limit = llm_call_limit
        self.plan_validation_limit = plan_validation_limit
        #: token 成本软预算（0 = 不设上限，仅做统计）。只用于成本预警，不触发硬停止。
        self.token_budget = token_budget
        self.warn_ratio = warn_ratio
        self.llm_calls = 0
        self.plan_validations = 0
        self.tool_retries = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.probe_calls = 0
        #: 累计 token 是否已越过软预算（供调用方记录告警，不改变运行流程）
        self.token_warning_emitted = False
        #: 调用次数是否已越过警示线（§7.8.4 是「达到 90% 时发出警示」，属于一次事件，
        #: 每个循环只发一次；否则越过 90% 后的每次调用都会重复堆积同一告警）
        self.llm_warning_emitted = False
        #: 待被主控取走的预算告警；取走后清空，保证同一条告警只落一次
        self._pending_warnings: list[dict[str, object]] = []

    # -- LLM ---------------------------------------------------------------

    @property
    def warning_threshold(self) -> int:
        """警示线（默认 90%，§7.8.4）。上限为 0 表示不限制，警示线也为 0。

        上限很小（如 1）时 ``int(1*0.9) == 0``，若不兜底会让警示能力被静默关闭；
        因此上限为正时警示线至少为 1。
        """
        if self.llm_call_limit <= 0:
            return 0
        return max(1, int(self.llm_call_limit * self.warn_ratio))

    @property
    def is_warning(self) -> bool:
        return self.llm_call_limit > 0 and self.llm_calls >= self.warning_threshold

    @property
    def is_exhausted(self) -> bool:
        return self.llm_call_limit > 0 and self.llm_calls >= self.llm_call_limit

    @property
    def tokens_total(self) -> int:
        """本次运行累计 token 总数（入 + 出），用于成本统计与软预算判定。"""
        return self.tokens_in + self.tokens_out

    @property
    def is_token_warning(self) -> bool:
        """累计 token 是否已达软预算（仅软预警，不硬停止）。"""
        return self.token_budget > 0 and self.tokens_total >= self.token_budget

    def drain_warnings(self) -> list[dict[str, object]]:
        """取走当前累计的预算告警。

        由主控在每个阶段结束后调用，转成运行日志备注。取走后列表清空。
        两类告警各自有 ``*_warning_emitted`` 标记，保证整个循环只发一次，
        不会因为多次调用本方法而在后续阶段重复出现。
        """
        pending, self._pending_warnings = self._pending_warnings, []
        return pending

    def consume_llm_call(self, *, tokens_in: int = 0, tokens_out: int = 0) -> None:
        """在**真实发起**一次 LLM 调用前调用；达上限则抛 ``LLMBudgetExceeded``。"""
        if self.zero_llm:
            raise LLMBudgetExceeded(
                "本次触发级别为 T0（零评测侧 LLM），不允许发起 LLM 调用",
                error_code="LLM_NOT_ALLOWED_FOR_LEVEL",
                detail={"level": "T0", "llm_calls": self.llm_calls},
            )
        if self.is_exhausted:
            raise LLMBudgetExceeded(
                f"本循环 LLM 调用已达上限 {self.llm_call_limit}，停止新增 LLM 动作",
                error_code="LLM_BUDGET_EXCEEDED",
                detail={"llm_calls": self.llm_calls, "limit": self.llm_call_limit},
            )
        self.llm_calls += 1
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        # §7.8.4「达到 90% 时发出警示」：一次事件，越线后只发一次。
        if self.is_warning and not self.llm_warning_emitted:
            self.llm_warning_emitted = True
            self._pending_warnings.append({
                "code": "LLM_BUDGET_WARNING",
                "used": self.llm_calls,
                "limit": self.llm_call_limit,
                "threshold": self.warning_threshold,
            })

    def record_tokens(self, *, tokens_in: int = 0, tokens_out: int = 0) -> None:
        """在拿到模型响应后**回填** token 用量（仅统计，不触发限额判定）。

        与 ``consume_llm_call`` 的分工：后者在发请求前计「调用次数」，此处事后补记
        token 成本；两者解耦，token 只参与成本统计与软预警（§7.8.4）。
        """
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        if self.is_token_warning and not self.token_warning_emitted:
            self.token_warning_emitted = True
            self._pending_warnings.append({
                "code": "TOKEN_BUDGET_WARNING",
                "used": self.tokens_total,
                "limit": self.token_budget,
            })

    def consume_plan_validation(self) -> bool:
        """登记一次计划校验重试；返回是否仍在允许范围内。"""
        self.plan_validations += 1
        return self.plan_validations <= self.plan_validation_limit

    def consume_tool_retry(self) -> None:
        self.tool_retries += 1

    def consume_probe_call(self) -> None:
        self.probe_calls += 1


def utcnow() -> datetime:
    """统一时区（v3.0 §8.1 使用 timestamp，工程约定 UTC）。"""
    return datetime.now(timezone.utc)


@dataclass
class RoundRecord:
    """一轮「规划 → 行动 → 归因」的完整记录（多轮诊断循环用）。

    既保存**摘要字段**（``plan_ref`` / ``evidence_count`` / ``evidence_ids`` 等，便于快速检索），
    也保存**完整产物**（``recipe`` / ``action_report`` / ``attribution_output``），
    实现多轮间阶段产物**按轮隔离**——每轮产物独立留存，不被下一轮覆盖。
    """

    round: int
    plan_ref: str = ""
    evidence_count: int = 0
    #: 本轮证据 ID 集合（排序去重）。仅作展示与追溯，**不参与回边判定**——
    #: 下一轮执行同样的步骤会产出同样的 ID，用 ID 判「有无新证据」必然误判。
    evidence_ids: tuple[str, ...] = ()
    #: 本轮证据指纹（ID + 来源 + 定位 + 支持关系摘要，按 ID 排序后取 sha256 前 16 位）。
    #: 回边判定以此为准：内容变了才算新证据。
    evidence_digest: str = ""
    attribution_status: str = ""
    #: 本轮归因提出的补查项（`proposed_checks`），供下一轮判断「补查方向是否被执行」。
    proposed_checks: tuple[str, ...] = ()
    #: 本轮结束时是否判定需要回到规划继续取证（证据不足等）
    need_replan: bool = False
    #: 本轮终止原因（空表示本轮正常走完）
    note: str = ""
    #: 该轮完整产物（按轮隔离，独立留存）
    recipe: EvalRecipe | None = None
    action_report: ActionReport | None = None
    attribution_output: AttributionOutput | None = None


@dataclass
class RunContext:
    """跨阶段传递的运行上下文。

    v3.0 §1.1.1 要求阶段间交接 ``Incident``、计划、证据、归因与提案；本对象集中承载这些产物，
    并附带预算账本与模拟标记。阶段之间**只通过本对象交换数据**，不共享其它全局状态。

    写入约定：每个阶段只**新增**自己的产物字段，不原地改写上游阶段写下的对象
    （例如进化阶段写 ``queued_proposals``，不改 ``attribution_output``）。
    """

    run_id: str
    target_id: str
    trigger_level: TriggerLevel
    trigger_source: str
    trigger_time: datetime
    budget: BudgetLedger
    is_mock: bool = True
    sources: RunSources | None = None
    # 当前轮次（1 起）。单轮运行固定为 1；多轮循环每轮由 Runner 覆写。
    # 同组还持有历史轮次摘要（RoundRecord），供回边判定与按轮追溯使用。
    round: int = 1
    #: 最大诊断轮次（由 Runner 在创建上下文时写入，供 ContextBuilder 与阶段读取）。
    max_rounds: int = 1
    history: list[RoundRecord] = field(default_factory=list)
    #: 感知阶段的轮次幂等键（默认等于 ``run_id``）。多轮诊断每轮重新感知，
    #: 若沿用同一 ``run_id`` 会被事件存储判定为重放并取回上一轮事件，
    #: 故 Runner 每轮设为 ``{run_id}::r{round}``。
    perception_key: str = ""
    # 运行标识之外的诊断业务字段
    incident: Incident | None = None
    # 感知阶段交接的七值业务结果；感知未运行时为 None，下游据此区分「无事故」与「感知失败」
    # 阶段结束后由 Runner 校验并独立复制，日志不再依赖可变的 StageOutcome.extra。
    perception: PerceptionResult | None = None
    recipe: EvalRecipe | None = None
    # [ENG] Action 读取 dataset.list 后交给下一轮规划；不含题目和金标。
    dataset_catalog_snapshot: DatasetCatalogSnapshot | None = None
    action_report: ActionReport | None = None
    attribution_output: AttributionOutput | None = None
    # 进化阶段的产物：通过校验并进入审批队列的提案（**不改写** attribution_output 里的原始提案）
    queued_proposals: list[ChangeProposal] = field(default_factory=list)
    # 提案生命周期（框架期只记录状态流转，不做审批执行）
    proposal_statuses: dict[str, str] = field(default_factory=dict)
    terminal_state: AgentRunTerminalState | None = None
    completed_scope: str = ""
    # 审计用：阶段补充的结构化备注（错误、拒绝原因等），不参与业务判定
    notes: list[dict[str, Any]] = field(default_factory=list)
    # 持久化后由 Evolution 写入，普通 RunLog 通过引用定位提案。
    proposal_refs: dict[str, str] = field(default_factory=dict)
    original_batch: OriginalReportBatch | None = None
    action_batches: list[ActionBatchLink] = field(default_factory=list)
    #: 注入回滚关联：本次运行中 inject 成功但尚未 rollback 的记录（step_id + cleanup_token）。
    pending_cleanup: list[dict[str, Any]] = field(default_factory=list)

    # -- 便捷访问 ---------------------------------------------------------

    def add_note(self, stage: str, message: str, **extra: Any) -> None:
        self.notes.append({"stage": stage, "message": message, "at": utcnow().isoformat(), **extra})

    @property
    def evidence(self) -> list[EvidenceRef]:
        return list(self.action_report.evidence) if self.action_report else []

    def evidence_ids(self) -> set[str]:
        return {e.evidence_id for e in self.evidence}

    def checks_addressed(self, previous_checks: tuple[str, ...]) -> bool:
        """上一轮的补查任务是否被本轮计划**安排**（check_ref 引用）且**实际尝试**。

        契约 4.1.4：基于有效 check_ref 与实际执行事实，不再按工具名称匹配。
        - 解析上一轮 ``proposed_checks``（JSON 字符串）取有效 ``check_id`` 集合；
        - 本轮计划的 ``RecipeStep.check_ref`` 引用了至少一个有效任务；
        - 且该步骤有对应的实际执行结果（``StepResult.status`` 非 ``SKIPPED_BY_BUDGET``）。

        注意：这里只判断「是否响应补查」（安排 + 尝试），**不等于获得证据或满足目标**——
        证据是否充分仍由归因 LLM 依据实际证据判断。
        """
        if not previous_checks:
            return False
        valid_ids: set[str] = set()
        for raw in previous_checks:
            try:
                obj = json.loads(raw) if isinstance(raw, str) else raw
            except (ValueError, TypeError):
                continue
            if isinstance(obj, dict) and obj.get("check_id"):
                valid_ids.add(str(obj["check_id"]))
        if not valid_ids:
            return False
        steps = self.recipe.steps if self.recipe else []
        results = (
            {r.step_id: r for r in self.action_report.steps}
            if self.action_report is not None else {}
        )
        for step in steps:
            if step.check_ref and step.check_ref in valid_ids:
                result = results.get(step.step_id)
                if result is not None and result.status is not StepStatus.SKIPPED_BY_BUDGET:
                    return True
        return False

    def evidence_digest(self) -> str:
        """本轮证据的内容指纹：用于判定「相比上一轮有没有拿到新东西」。

        为什么不用 ID 集合：``action.py`` 按 ``step_id`` 编号（``EV-01``…），
        下一轮执行同样的步骤必然得到同样的 ID 集合，ID 比对会把「又查了一遍、
        拿到了新的检索结果」误判成「没有新证据」，导致多轮补查在第一轮回边后即停。

        为什么含 ``supports`` 与 ``summary``：同一探针两次调用返回的片段内容
        体现在证据摘要里；只比 ID 或只比数量都无法反映内容变化。
        排序后取哈希，保证同一组证据无论顺序如何得到同一指纹。
        """
        parts = sorted(
            f"{e.evidence_id}|{e.source.value}|{e.locator}|{e.supports}|{e.summary}"
            for e in self.evidence
        )
        if not parts:
            return ""
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]

    def build_history_actions(self) -> list[dict[str, Any]]:
        """历史动作视图（契约 4.1.5 ④）：供重复动作校验与规划模型读取。

        遍历**当前运行的所有历史轮次**（非仅上一轮），按 step_id 关联
        ``RecipeStep`` 与 ``StepResult``，派生不含轮次/步骤/补查编号的
        ``action_key``（工具名 + 规范化参数）。``scope_ref`` 暂以空值派生——
        目标/数据版本变化由 params 里的 version 字段显式携带。
        """
        actions: list[dict[str, Any]] = []
        for record in self.history:
            steps = (
                {s.step_id: s for s in record.recipe.steps}
                if record.recipe is not None else {}
            )
            results = (
                {r.step_id: r for r in record.action_report.steps}
                if record.action_report is not None else {}
            )
            for step_id in sorted(set(steps) | set(results)):
                step = steps.get(step_id)
                result = results.get(step_id)
                tool = step.tool if step is not None else (result.tool if result is not None else "")
                params = dict(step.params) if step is not None else {}
                actions.append({
                    "round": record.round,
                    "step_id": step_id,
                    "tool": tool,
                    "params": params,
                    "status": result.status.value if result is not None else "NOT_EXECUTED",
                    "is_mock": result.is_mock if result is not None else True,
                    "action_key": action_key(tool, params),
                })
        return actions

    def build_evidence_delta(self) -> dict[str, Any]:
        """证据增量判断（契约 4.1.5 ⑤）：跨轮比较逐条证据内容指纹。

        - 逐条 ``content_digest`` 只含事实字段（source/locator/supports/summary），
          **不含 evidence_id / produced_by_step**，避免临时编号变化造成重复误判；
        - 比较范围为**当前运行所有历史轮次**，而非仅相邻一轮（解决 A→B→A 误判）；
        - 内容无法可靠派生（summary/supports/locator 全空）时 ``content_digest=None``，
          不计入新增或重复，如实记录 ``incomparable``；
        - ``evidence_updated`` 仅表示「取得此前未掌握的观测内容」，诊断价值由归因判断。
        """
        historical: dict[str, str] = {}
        for record in self.history:
            if record.action_report is None:
                continue
            for e in record.action_report.evidence:
                digest = evidence_content_digest(e)
                if digest is not None:
                    historical.setdefault(digest, f"r{record.round}-{e.evidence_id}")
        new_refs: list[str] = []
        duplicate_refs: list[str] = []
        incomparable: list[str] = []
        current = self.action_report.evidence if self.action_report is not None else []
        for e in current:
            digest = evidence_content_digest(e)
            if digest is None:
                incomparable.append(e.evidence_id)
            elif digest in historical:
                duplicate_refs.append(e.evidence_id)
            else:
                new_refs.append(e.evidence_id)
        return {
            "new_evidence_refs": new_refs,
            "duplicate_evidence_refs": duplicate_refs,
            "incomparable_refs": incomparable,
            "evidence_updated": bool(new_refs),
        }


def action_key(tool: str, params: dict[str, Any] | None) -> str:
    """动作比较标识（契约 4.1.5 ④）：工具名 + 规范化参数，不含轮次/步骤/补查编号。

    参数按 key 排序后 JSON 序列化，保证字典顺序不影响比较；``default=str`` 兜底
    非 JSON 标量，避免序列化抛错导致无法比较。
    """
    try:
        norm = json.dumps(params or {}, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        norm = repr(params)
    return f"{tool}|{norm}"


def evidence_content_digest(evidence: EvidenceRef) -> str | None:
    """证据内容指纹（契约 4.1.5 ⑤）：只含观测事实，不含临时编号/存储位置。

    source/locator/supports/summary 全空时无法可靠派生内容指纹，返回 None。
    """
    parts = f"{evidence.source.value}|{evidence.locator}|{evidence.supports}|{evidence.summary}"
    if not any(part.strip() for part in (evidence.locator, evidence.supports, evidence.summary)):
        return None
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "BudgetLedger",
    "RoundRecord",
    "RunContext",
    "action_key",
    "evidence_content_digest",
    "utcnow",
]
