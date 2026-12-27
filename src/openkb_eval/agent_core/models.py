"""EvalAgent 公共数据结构（跨阶段交接对象的唯一来源）。

字段主要依据《OpenKB-Eval EvalAgent 设计方案 v3.0》第 8 章；感知交接与
Incident 可选追溯字段已按 v3.2 §8.1.1、§8.1.9 更新：

- §8.1.1 ``Incident``
- §8.1.2 ``EvalRecipe``
- §8.1.3 ``Attribution``
- §8.1.4 ``AttributionOutput``
- §8.1.5 ``ChangeProposal``
- §8.1.7 ``AgentRunLog``
- §8.1.8 ``AgentRunTerminalState`` / ``Attribution.status`` / ``ChangeProposal.status`` /
  ``rollback_status``
- §8.2.1 ``ToolSpec``
- §8.4.3 内部错误类别（见 ``errors.AgentErrorKind``）

标记说明：
    ``[ENG]`` = 设计方案未定义、为本轮框架实现而新增的工程设计字段；每处均注明理由。
    非 ``[ENG]`` 的字段与枚举值遵循上述对应版本的正式契约。
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# 枚举（v3.0 §8.1.8 为唯一权威定义）
# ---------------------------------------------------------------------------


class TriggerType(str, Enum):
    """§8.1.1 ``Incident.trigger_type``；§1.3.1 T0–T3 之外的触发来源。"""

    METRIC_DROP = "metric_drop"
    SCHEDULED = "scheduled"
    MANUAL = "manual"
    CI = "ci"


class IncidentStatus(str, Enum):
    """§8.1.1 ``Incident.status``。"""

    OPEN = "open"
    IGNORED = "ignored"
    ASSIGNED = "assigned"
    CLOSED = "closed"


class StageName(str, Enum):
    """§8.1.7 ``AgentRunLog.stages[].stage``。"""

    PERCEIVING = "PERCEIVING"
    PLANNING = "PLANNING"
    ACTING = "ACTING"
    ATTRIBUTING = "ATTRIBUTING"
    EVOLVING = "EVOLVING"


class Executor(str, Enum):
    """§8.1.7 ``AgentRunLog.stages[].executor``。"""

    DETERMINISTIC = "DETERMINISTIC"
    LLM = "LLM"
    HITL = "HITL"


class TriggerLevel(str, Enum):
    """§8.1.7 ``AgentRunLog.trigger.level``；§1.3.1。"""

    T0 = "T0"
    T1 = "T1"
    T2 = "T2"
    T3 = "T3"


class AgentRunTerminalState(str, Enum):
    """§8.1.8 ``AgentRunTerminalState``（八个值，不得合并为泛化「失败」）。"""

    COMPLETED = "COMPLETED"
    NO_INCIDENT = "NO_INCIDENT"
    PLAN_FAILED = "PLAN_FAILED"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    EXEC_FAILED = "EXEC_FAILED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    ABORTED = "ABORTED"


class AttributionStatus(str, Enum):
    """§8.1.3 / §8.1.8 ``Attribution.status``。"""

    SUFFICIENT_EVIDENCE = "SUFFICIENT_EVIDENCE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    EVIDENCE_CONFLICT = "EVIDENCE_CONFLICT"
    UNRESOLVED = "UNRESOLVED"


class RootCauseClass(str, Enum):
    """§8.1.3：正式根因只有四类，不增加第五种「未知」。"""

    DATA = "DATA"
    RETRIEVAL = "RETRIEVAL"
    EXTRACTION = "EXTRACTION"
    CONFIG_PROMPT = "CONFIG_PROMPT"


class EvidenceSource(str, Enum):
    """§8.1.3 ``Attribution.evidence_chain[].source``。"""

    PROBE_RAW = "PROBE_RAW"
    CHANGE_LOG = "CHANGE_LOG"
    METRIC_RESULT = "METRIC_RESULT"


class ProposalType(str, Enum):
    """§8.1.5 ``ChangeProposal.proposal_type``（本期允许的四类）。"""

    TARGET_DATA = "target_data"
    RETRIEVAL_CONFIG = "retrieval_config"
    EXTRACTION_CONFIG = "extraction_config"
    PROMPT_CONFIG = "prompt_config"


#: 四类提案类型 → 三类变更对象（§3.4.8）的领域映射。
#: 变更对象是「评测系统自身可回滚状态」的组件名（执行器路由键），与业务层的
#: ``ChangeProposal.target_component``（如 ``hnu_grad.retrieval``）是两套命名空间：
#: 前者决定「改哪类对象」，后者只是展示用「被测系统的哪个组件」。
_PROPOSAL_TYPE_COMPONENT = {
    ProposalType.TARGET_DATA: "redteam",
    ProposalType.RETRIEVAL_CONFIG: "retrieval",
    ProposalType.EXTRACTION_CONFIG: "target",
    ProposalType.PROMPT_CONFIG: "judge",
}


def change_component(proposal_type: ProposalType) -> str:
    """把提案类型归一化为三类变更对象的组件名（执行器路由键）。"""
    try:
        return _PROPOSAL_TYPE_COMPONENT[proposal_type]
    except KeyError:
        raise ValueError(f"未知提案类型: {proposal_type!r}") from None


class RiskLevel(str, Enum):
    """§8.1.5 ``ChangeProposal.risk_level``；§6.3.3 审批分级。"""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class ApprovalMode(str, Enum):
    """§8.1.5 ``approval_mode``：默认 MANUAL，自动放行需 D-02 获批。"""

    MANUAL = "MANUAL"
    AUTO_RELEASE_IF_ELIGIBLE = "AUTO_RELEASE_IF_ELIGIBLE"


class ProposalStatus(str, Enum):
    """§8.1.5 / §8.1.8 ``ChangeProposal.status``（提案主生命周期）。"""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    APPLIED = "APPLIED"
    VERIFYING = "VERIFYING"
    CONFIRMED = "CONFIRMED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"
    DEFERRED = "DEFERRED"


class RollbackStatus(str, Enum):
    """§8.1.5 / §8.1.8 ``rollback_status``（回滚操作状态，与主状态分开记录）。"""

    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class ToolLayer(str, Enum):
    """§8.2.1 ``ToolSpec.layer``。"""

    PROBE = "PROBE"
    METRIC = "METRIC"
    DATASET = "DATASET"
    REPORT = "REPORT"


class ToolSideEffect(str, Enum):
    """§8.2.1 ``ToolSpec.side_effects``。"""

    READ_ONLY = "READ_ONLY"
    WRITE_RESULT = "WRITE_RESULT"
    WRITE_DATASET = "WRITE_DATASET"
    INJECT = "INJECT"


# ---------------------------------------------------------------------------
# 基础模型
# ---------------------------------------------------------------------------


class _Base(BaseModel):
    """统一基类：禁止未声明字段，避免各阶段偷偷扩展契约（§7.1 状态与字段不得另行扩展）。"""

    model_config = ConfigDict(extra="forbid", frozen=False, use_enum_values=False)


# ---------------------------------------------------------------------------
# §8.1.1 Incident
# ---------------------------------------------------------------------------


class MetricResultStatus(str, Enum):
    """单项指标结果状态（v3.2 §8.1.8）。批次就绪状态单独表示。"""

    MEASURABLE = "MEASURABLE"
    N_A = "N_A"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"


class MetricPoint(_Base):
    """§8.1.1 指标窗口点；可选字段只保存上游实际提供的追溯信息。"""

    period: str
    value: float
    sample_size: int = Field(ge=0)
    # 跨批次趋势需逐点回指来源；窗口级 batch_id 仅在整窗同批次时填写。
    batch_id: str | None = None
    computed_at: datetime | None = None
    ci_lower: float | None = None
    ci_upper: float | None = None


class MetricWindowEntry(_Base):
    """§8.1.1 ``Incident.metric_window[]`` 的可比较序列。"""

    metric_id: str
    dataset_version: str
    scope_key: str | None = None  # Shared results can differ by track/source for the same version.
    metric_version: str | None = None
    batch_id: str | None = None
    points: list[MetricPoint] = Field(min_length=1)


class Incident(_Base):
    """§8.1.1 感知阶段输出。由确定性代码创建，``summary`` 不得由 LLM 编造。"""

    incident_id: str
    target_id: str
    trigger_type: TriggerType
    triggered_at: datetime
    metric_ids: list[str] = Field(default_factory=list)
    metric_window: list[MetricWindowEntry] = Field(default_factory=list)
    dataset_versions: list[str] = Field(default_factory=list)
    rule_refs: list[str] = Field(default_factory=list)
    summary: str
    evidence_refs: list[str] = Field(default_factory=list)
    capability_snapshot_ref: str | None = None
    status: IncidentStatus = IncidentStatus.OPEN


# ---------------------------------------------------------------------------
# [ENG] 证据对象
# ---------------------------------------------------------------------------


class EvidenceRef(_Base):
    """本轮框架的证据对象。

    v3.0 §8.1.3 只定义了 ``evidence_chain[]`` 的**内联字段**
    （``evidence_id / source / locator / supports``），没有独立顶层对象。
    框架期需要一个可被行动阶段产出、又被归因阶段引用的载体，故在此定义；
    ``source / locator / evidence_id`` 三个字段与 §8.1.3 完全一致。

    [ENG] 新增字段及理由：
        produced_by_step  —— 让证据能回指 ``EvalRecipe.steps[].step_id``（§4.9.2 AG-05）
        summary           —— 日志与上下文摘要，避免把原始响应塞进普通日志（§7.8.3）
        is_mock           —— 显式标注模拟证据，防止 Mock 结果被当成真实评测（本轮硬要求）
    """

    evidence_id: str
    source: EvidenceSource
    locator: str
    supports: str = ""
    produced_by_step: int
    summary: str = ""
    is_mock: bool = False


# ---------------------------------------------------------------------------
# §8.1.2 EvalRecipe
# ---------------------------------------------------------------------------


class RecipeStep(_Base):
    """§8.1.2 ``EvalRecipe.steps[]``。"""

    step_id: int
    tool: str
    params: dict[str, Any] = Field(default_factory=dict)
    purpose: str
    expected_evidence: str
    stop_condition: str
    #: A2-2 补查任务关联字段（项目记录 4.1.4）：关联有效补查任务编号；空表示常规取证步骤。
    check_ref: str = ""


class DatasetRef(_Base):
    """§8.1.2 ``EvalRecipe.dataset_refs[]``。仅引用数据集与版本，不携带金标原文。"""

    dataset_id: str
    dataset_version: str


class SamplingIntent(_Base):
    """§8.1.2 ``EvalRecipe.sampling_intent``。"""

    sample_size: int | None = None
    stratification: list[str] = Field(default_factory=list)
    rationale: str = ""


class EvalRecipe(_Base):
    """§8.1.2 规划阶段输出。未经确定性校验不得执行（§3.5）。"""

    recipe_id: str
    incident_ref: str
    intent: str
    steps: list[RecipeStep] = Field(min_length=1)
    dataset_refs: list[DatasetRef] = Field(default_factory=list)
    sampling_intent: SamplingIntent = Field(default_factory=SamplingIntent)
    execution_policy_ref: str = ""
    rationale: str = ""

    @model_validator(mode="after")
    def _unique_step_ids(self) -> EvalRecipe:
        ids = [s.step_id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("EvalRecipe.steps[].step_id 必须唯一")
        return self


# ---------------------------------------------------------------------------
# §8.1.3 Attribution
# ---------------------------------------------------------------------------


class EvidenceChainEntry(_Base):
    """§8.1.3 ``Attribution.evidence_chain[]``（内联字段，与证据对象通过 evidence_id 关联）。"""

    evidence_id: str
    source: EvidenceSource
    locator: str
    supports: str


class Attribution(_Base):
    """§8.1.3 归因结果。``root_cause_class`` 可为空，但状态必须反映不确定性。"""

    attribution_id: str
    incident_ref: str
    status: AttributionStatus
    root_cause_class: RootCauseClass | None = None
    hypothesis: str
    evidence_chain: list[EvidenceChainEntry] = Field(default_factory=list)
    contradicting_evidence: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    confidence_note: str = ""
    needs_further_probe: bool = False
    proposed_checks: list[str] = Field(default_factory=list)
    source_run_ids: list[str] = Field(default_factory=list)

    @field_validator("proposed_checks", mode="before")
    @classmethod
    def _coerce_proposed_checks(cls, value: Any) -> Any:
        """A2-2：接受结构化对象或 JSON 字符串，统一序列化为 ``list[str]``（JSON 字符串）。

        模型可输出 ``[{target, expected_evidence, tool?}]`` 结构化对象，也可直接输出
        JSON 字符串；二者都规范化为字符串数组，供 Python 校验、编号后存储。
        """
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            return value
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, (dict, list)):
                out.append(json.dumps(item, ensure_ascii=False))
            else:
                out.append(str(item))
        return out

    @model_validator(mode="after")
    def _checks_required_when_needed(self) -> Attribution:
        """§8.1.3：``needs_further_probe=true`` 时必须给出可验证的补查目标。"""
        if self.needs_further_probe and not self.proposed_checks:
            raise ValueError("needs_further_probe=true 时 proposed_checks 不得为空")
        return self


# ---------------------------------------------------------------------------
# §8.1.5 ChangeProposal
# ---------------------------------------------------------------------------


class ChangeContent(_Base):
    """§8.1.5 ``ChangeProposal.change_content``。"""

    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)


class ChangeProposal(_Base):
    """§8.1.5 进化提案。由归因阶段生成，进化阶段只校验与管理，不调用 LLM 起草。"""

    proposal_id: str
    incident_ref: str
    attribution_ref: str
    proposal_type: ProposalType
    target_component: str
    change_content: ChangeContent
    rationale: str = Field(min_length=1)
    evidence_chain: list[str] = Field(min_length=1)
    expected_gain: str = Field(min_length=1)
    verification_recipe: str = ""
    rollback_plan: str = Field(min_length=1)
    risk_level: RiskLevel
    approval_mode: ApprovalMode = ApprovalMode.MANUAL
    status: ProposalStatus = ProposalStatus.PENDING
    rollback_status: RollbackStatus = RollbackStatus.NOT_REQUIRED
    lifecycle_event_refs: list[str] = Field(default_factory=list)
    proposer: Literal["EvalAgent"] = "EvalAgent"


# ---------------------------------------------------------------------------
# §8.1.4 AttributionOutput（归因阶段正式交接对象）
# ---------------------------------------------------------------------------


class AttributionOutput(_Base):
    """§8.1.4：归因结论 + 0–N 张提案。提案生成属于归因阶段，不推迟到进化阶段。"""

    attribution: Attribution
    change_proposals: list[ChangeProposal] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 行动阶段结果（[ENG]：v3.0 §4.8.2 要求向归因交付执行状态与证据，但未给独立对象）
# ---------------------------------------------------------------------------


class StepStatus(str, Enum):
    """[ENG] 单步执行状态。

    取值刻意区分了 v3.0 §4.4 明确要求分开的情形：
        OK                    —— 执行成功
        NOT_SUPPORTED         —— 能力明确不支持（不得记为成功，也不得记为「没有异常」）
        NEGOTIATION_FAILED    —— 能力协商请求失败（与「不支持」分开，§4.4）
        FAILED                —— 工具执行失败且不可恢复
        UNCERTAIN             —— 结果无法判定
        SKIPPED_BY_BUDGET     —— 预算或任务限制导致未执行完（§4.4 最后一行）
    """

    OK = "OK"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    NEGOTIATION_FAILED = "NEGOTIATION_FAILED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    SKIPPED_BY_BUDGET = "SKIPPED_BY_BUDGET"


class StepResult(_Base):
    """[ENG] 行动阶段单步结果。

    依据 §4.9.2 AG-05：每个步骤均有输入摘要、输出引用、状态、耗时与错误信息。
    ``error_code`` 一律为字符串（``"1001"`` / ``"INVALID_PARAMS"``），空表示成功。
    """

    step_id: int
    tool: str
    status: StepStatus
    evidence_refs: list[str] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = 0
    retry_count: int = 0
    is_mock: bool = True


class ActionReport(_Base):
    """[ENG] 行动阶段交给归因阶段的汇总（§4.8.2 向归因阶段交付）。"""

    recipe_id: str
    steps: list[StepResult] = Field(default_factory=list)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    incomplete_reason: str | None = None

    def evidence_ids(self) -> set[str]:
        """供归因校验器做证据回指校验（§5.5.1：证据 ID 须存在于当前记录中）。"""
        return {e.evidence_id for e in self.evidence}


# ---------------------------------------------------------------------------
# 感知阶段结果（v3.2 §8.1.9 定义七值交接结果与结构化对象）
# ---------------------------------------------------------------------------


class PerceptionOutcome(str, Enum):
    """v3.2 §8.1.9 的七种阶段业务结果；具体原因留在 ``detail`` / ``reason``。

    七值不得缩减。其中 ``INPUT_INVALID`` 表示「感知输入本身非法」（目标不一致、
    触发类型非法、窗口校验失败等），与「规则没命中」``NO_INCIDENT`` 严格区分——
    前者是输入/配置问题，后者是业务判定结果。
    """

    INCIDENT = "INCIDENT"
    NO_INCIDENT = "NO_INCIDENT"
    COMPARISON_INVALID = "COMPARISON_INVALID"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    RESULT_NOT_READY = "RESULT_NOT_READY"
    RULE_CONFIG_ERROR = "RULE_CONFIG_ERROR"
    INPUT_INVALID = "INPUT_INVALID"


class RuleResult(_Base):
    """[ENG] 单条规则的求值结果，便于审计「实际使用的规则版本及命中结果」（§2.8.2）。"""

    rule_id: str
    rule_version: str
    matched: bool
    reason: str
    # [ENG] 按指标和执行状态记录规则，供混合结果及错误路径审计。
    metric_id: str = ""
    status: str = "EVALUATED"
    scope_key: str | None = None


class PerceptionResult(_Base):
    """v3.2 §8.1.9 阶段输出；业务类别、结构化原因与人读原因分开。"""

    outcome: PerceptionOutcome
    detail: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1)
    incident: Incident | None = None
    rule_results: list[RuleResult] = Field(default_factory=list)

    @model_validator(mode="after")
    def incident_matches_outcome(self) -> PerceptionResult:
        """只有建单结果能交付 Incident，避免下游误把异常结果交给规划。"""
        if (self.outcome is PerceptionOutcome.INCIDENT) != (self.incident is not None):
            raise ValueError("incident 非空当且仅当 outcome 为 INCIDENT")
        return self

    @model_validator(mode="after")
    def result_status_uses_handoff_values(self) -> PerceptionResult:
        """三值交接状态与上游四值指标结果分开；未知来源只保留原始状态。"""
        if "result_status" in self.detail:
            status = self.detail["result_status"]
            if type(status) is not str or status not in {"PENDING", "N_A", "FAILED"}:
                raise ValueError("detail.result_status 只能是 PENDING、N_A 或 FAILED")
        return self


# ---------------------------------------------------------------------------
# §8.1.7 AgentRunLog
# ---------------------------------------------------------------------------


class StageRecord(_Base):
    """§8.1.7 ``AgentRunLog.stages[]``。

    ``status`` 为阶段自身状态（``INCIDENT`` / ``PLAN_OK`` / ``PARTIAL`` …）；
    ``phase_status`` 为 [ENG] 终态口径：阶段正常结束时为 ``OK``，被本阶段终止时为对应
    ``AgentRunTerminalState``（如 ``BUDGET_EXCEEDED``），由主控统一写入。
    两者分开，避免「阶段成功但被预算叫停」被读成「阶段失败」。
    """

    stage: StageName
    executor: Executor
    status: str
    phase_status: str = "OK"
    started_at: datetime
    ended_at: datetime
    input_ref: str = ""
    output_ref: str = ""
    llm_calls: int = 0
    probe_calls: int = 0
    #: 本阶段记录所属的轮次（1 起）。单轮运行记为 1；多轮循环中感知/进化等跨轮阶段也记其所在轮。
    round: int = 1


class TriggerInfo(_Base):
    """§8.1.7 ``AgentRunLog.trigger``。"""

    level: TriggerLevel
    source: str
    timestamp: datetime


class RunCost(_Base):
    """§8.1.7 ``AgentRunLog.total_cost``。token 用量只作成本统计，不替代调用次数。"""

    llm_calls: int = 0
    probe_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0


class MockBoundary(_Base):
    """[ENG] 模拟边界声明。

    用户要求「模拟输入、调用、证据及最终输出均有明确的模拟标记，避免误认为真实测评结果」；
    v3.0 P.4 要求「使用 Mock 的阶段只能标记为阶段自测通过」。此对象把该边界写进运行记录本身，
    使下游（报告、页面、后续联调）无法把 Mock 结果误读为真实结果。
    """

    probe: bool = True
    metric: bool = True
    llm: bool = True
    dataset: bool = True
    persistence: bool = True
    note: str = "MOCK：本运行不调用真实模型、Probe、Metric、Dataset，也不写入正式评测结果"


class RunLogNote(_Base):
    """[ENG] 普通运行记录的备注投影，不保存异常正文或远端 detail。

    ``notes`` 为 B 侧本地日志扩展；A/B 合入时需升级读取端。
    感知业务原因仍由 PerceptionResult 承载，不用备注替代业务结果。

    D-3 方案 B（2026-11-25）：新增 ``message``，只接受**白名单短语**，由
    ``evolve.runlog._safe_note_message`` 在投影时逐条校验；不在白名单的
    文本一律丢弃（``message_omitted=True`` 标记丢弃事实，不静默）。
    这样既能让「阶段执行被拒绝」「运行因异常中止」等说明落库，
    又不会把远端 detail / 异常正文 / 参数原文带进审计记录。
    """

    stage: StageName
    at: datetime | None = None
    message: str | None = Field(default=None, max_length=200)
    message_omitted: bool = False
    error_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_:-]{1,96}$")
    error_type: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,95}$")
    stopped: bool = False
    error_code_omitted: bool = False


class RunSources(_Base):
    """[ENG] Explicit provenance for opt-in mixed or live demo runs."""

    llm: Literal["mock", "online", "not_used"]
    perception_input: Literal["mock", "replay", "shared"]
    # live 表示本轮通过真实 HTTP 服务调用（Probe/Metric/Dataset），不是 Mock 夹具。
    probe: Literal["mock", "live", "not_used"]
    metric: Literal["mock", "replay", "shared", "live", "not_used"]
    dataset: Literal["mock", "replay", "shared", "live", "not_used"]
    persistence: Literal["memory", "local_sqlite"]


class OriginalReportBatch(_Base):
    """Report/Task detail identity, not the shared SQLite run_code."""

    batch_id: str
    task_id: str | None = None
    evidence_refs: tuple[str, ...] = ()


class ActionBatchLink(_Base):
    round: int = Field(ge=1)
    step_id: int
    diagnostic_id: str
    task_id: str
    batch_id: str
    evidence_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    is_mock: bool


class AgentRunLog(_Base):
    """§8.1.7 运行记录。所有运行均须留痕，包括失败与预算耗尽。"""

    run_id: str
    previous_run_id: str | None = None
    trigger: TriggerInfo
    stages: list[StageRecord] = Field(default_factory=list)
    terminal_state: AgentRunTerminalState
    completed_scope: str = ""
    total_cost: RunCost = Field(default_factory=RunCost)
    mock_boundary: MockBoundary = Field(default_factory=MockBoundary)
    sources: RunSources | None = None
    original_batch: OriginalReportBatch | None = None
    action_batches: list[ActionBatchLink] = Field(default_factory=list)
    # [ENG] rules_version：§2.8.2 要求保存实际使用的规则版本，便于区分示例规则与正式规则。
    rules_version: str = ""
    # 感知阶段交接结果（§2.5.2 七值 + detail/reason + Incident + 规则结果），用于回读解释
    # 「未就绪 / 不可比 / 持久化拒绝」的具体原因；未经过感知的运行为 None。
    perception: PerceptionResult | None = None
    # [ENG] 只保存白名单结构化元数据，避免直接持久化 RunContext.notes。
    notes: list[RunLogNote] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# §8.2.1 ToolSpec
# ---------------------------------------------------------------------------


class ToolSpec(_Base):
    """§8.2.1 工具契约。``requires_credentials`` 与 ``requires_operation_auth`` 不可混为一谈。"""

    name: str
    layer: ToolLayer
    params_schema: dict[str, Any] = Field(default_factory=dict)
    returns_schema: dict[str, Any] = Field(default_factory=dict)
    requires_credentials: bool = False
    requires_operation_auth: bool = False
    idempotent: bool = True
    side_effects: ToolSideEffect = ToolSideEffect.READ_ONLY
    timeout_ms: int = 30_000
    error_semantics: list[str] = Field(default_factory=list)


__all__ = [
    "ActionReport",
    "AgentRunLog",
    "AgentRunTerminalState",
    "ApprovalMode",
    "Attribution",
    "AttributionOutput",
    "AttributionStatus",
    "ChangeContent",
    "change_component",
    "ChangeProposal",
    "DatasetRef",
    "EvalRecipe",
    "EvidenceChainEntry",
    "EvidenceRef",
    "EvidenceSource",
    "Executor",
    "Incident",
    "IncidentStatus",
    "MetricPoint",
    "MetricResultStatus",
    "MetricWindowEntry",
    "MockBoundary",
    "PerceptionOutcome",
    "PerceptionResult",
    "ProposalStatus",
    "ProposalType",
    "RecipeStep",
    "RiskLevel",
    "RollbackStatus",
    "RootCauseClass",
    "RuleResult",
    "RunCost",
    "RunLogNote",
    "SamplingIntent",
    "StageName",
    "StageRecord",
    "StepResult",
    "StepStatus",
    "ToolLayer",
    "ToolSideEffect",
    "ToolSpec",
    "TriggerInfo",
    "TriggerLevel",
    "TriggerType",
]
