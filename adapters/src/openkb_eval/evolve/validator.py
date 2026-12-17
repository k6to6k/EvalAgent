"""确定性校验器：决定能不能接受 LLM 输出 / 能不能执行计划。

依据：
- v3.0「运行机制图」§三 第 2 层：Parser/Validator 负责「结构合法 ≠ 业务行为合法」，
  需校验 Schema、工具名称、参数、证据引用、权限与预算。
- v3.0 §3.5.1 计划合法性校验清单（9 项）。
- v3.0 §3.5.2 可修正错误 vs 硬性拒绝。
- v3.0 §5.5.1 归因校验、§5.5.2 提案校验。
- v3.0 §8.1.4：归因交接对象须通过结构、证据引用与提案完整性校验后才可交给进化阶段。

本模块只做确定性判断，不产生任何业务结论；所有拒绝都必须带可定位的字段与原因。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from openkb_eval.core.models import (
    ActionReport,
    Attribution,
    AttributionOutput,
    AttributionStatus,
    ChangeProposal,
    EvalRecipe,
    RootCauseClass,
)
from openkb_eval.core.registry import ToolRegistry, validate_params
from openkb_eval.evolve.context import BudgetLedger

_ROOT_CAUSE_VALUES = frozenset(c.value for c in RootCauseClass)


@dataclass
class ValidationOutcome:
    """校验结果。``corrections`` 供规划阶段做受控纠正（§3.5.2「可修正错误」）。"""

    ok: bool
    errors: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)


class PlanValidator:
    """§3.5 计划合法性校验：Schema → 工具 → 参数 → 权限/副作用 → 范围 → 预算 → 证据契约。"""

    #: 本期禁止的动作（§3.5.2「试图修改正式分数、阈值、历史结果或金标」直接拒绝）
    FORBIDDEN_TOOL_PREFIXES = ("metric.write", "dataset.write", "report.override")

    def __init__(self, registry: ToolRegistry, *, allowed_incident_ref: str | None = None) -> None:
        self.registry = registry
        self.allowed_incident_ref = allowed_incident_ref

    def validate(self, recipe: EvalRecipe, budget: BudgetLedger) -> ValidationOutcome:
        errors: list[str] = []
        corrections: list[str] = []

        # 1. 关联事件（§3.4.1「与当前 Incident 一致」）
        if self.allowed_incident_ref and recipe.incident_ref != self.allowed_incident_ref:
            errors.append(
                f"EvalRecipe.incident_ref={recipe.incident_ref} 与当前 Incident "
                f"{self.allowed_incident_ref} 不一致"
            )

        # 2. 每步：工具白名单 + 参数 Schema + 禁止动作
        for step in recipe.steps:
            if step.tool.startswith(self.FORBIDDEN_TOOL_PREFIXES):
                errors.append(
                    f"step {step.step_id}: 工具 {step.tool} 属于本期禁止动作"
                    "（不得修改正式指标 / 金标 / 报告口径）"
                )
                continue
            if not self.registry.has(step.tool):
                # 未知工具属于「可修正」的错误（§3.5.2 第 2 行），但也必须被拒绝
                corrections.append(f"step {step.step_id}: 工具 {step.tool} 未注册")
                errors.append(f"step {step.step_id}: 工具 {step.tool} 未注册")
                continue
            spec = self.registry.get(step.tool).spec
            result = validate_params(spec, step.params)
            if not result.ok:
                errors.extend(f"step {step.step_id}: {msg}" for msg in result.errors)

            # 3. 证据契约：每步必须有 purpose / expected_evidence / stop_condition（§3.5.1 末行）
            if not step.purpose.strip():
                errors.append(f"step {step.step_id}: 缺少 purpose")
            if not step.expected_evidence.strip():
                errors.append(f"step {step.step_id}: 缺少 expected_evidence")
            if not step.stop_condition.strip():
                errors.append(f"step {step.step_id}: 缺少 stop_condition")

        # 4. 注入与越权：本期无授权体系，任何 inject 一律拒绝（R-8 / D-02）
        for step in recipe.steps:
            if step.tool.startswith("probe.inject"):
                errors.append(
                    f"step {step.step_id}: 注入类工具 {step.tool} 未获操作授权，本期不执行"
                )
            if self.registry.has(step.tool):
                spec = self.registry.get(step.tool).spec
                if spec.requires_operation_auth:
                    errors.append(
                        f"step {step.step_id}: 工具 {step.tool} 需要操作授权，本次任务未授权"
                    )

        # 5. 预算：计划不得自行提高预算或重试上限（§8.1.2 约束）
        if budget.is_exhausted:
            errors.append("本循环 LLM 预算已耗尽，不得继续新增分析动作")

        return ValidationOutcome(ok=not errors, errors=errors, corrections=corrections)


class AttributionValidator:
    """§5.5 归因与提案校验。"""

    def __init__(self, action_report: ActionReport) -> None:
        self.action_report = action_report

    # -- 归因 --------------------------------------------------------------

    def validate_attribution(self, attribution: Attribution) -> ValidationOutcome:
        errors: list[str] = []
        available = self.action_report.evidence_ids()

        # 1. 根因类别：只能是四类正式枚举（Pydantic 已保证），证据不足时可为空；
        #    这里的比较是可读的统一出口，取值越界由枚举在解析期拦截。
        if (
            attribution.root_cause_class is not None
            and attribution.root_cause_class.value not in _ROOT_CAUSE_VALUES
        ):  # pragma: no cover
            errors.append(f"非法根因类别: {attribution.root_cause_class}")

        # 2. 证据非空 + 证据 ID 必须存在（§5.5.1「每个 ID 均存在于当前可访问的记录中」）
        if (
            attribution.status is AttributionStatus.SUFFICIENT_EVIDENCE
            and not attribution.evidence_chain
        ):
            errors.append("证据充分状态必须提供非空 evidence_chain")
        for entry in attribution.evidence_chain:
            if entry.evidence_id not in available:
                errors.append(f"引用了本轮不存在的证据: {entry.evidence_id}")
            if not entry.locator.strip():
                errors.append(f"证据 {entry.evidence_id} 缺少 locator，无法回指")

        # 3. 事实与假设分离：hypothesis 不得为空（§5.5.1「拒绝把推断包装成事实」）
        if not attribution.hypothesis.strip():
            errors.append("hypothesis 不得为空")

        # 4. 缺失证据条目不得为空串（反证与缺失项必须如实呈现，§5.5.1）
        for text in attribution.missing_evidence:
            if not text.strip():
                errors.append("missing_evidence 中存在空条目")

        return ValidationOutcome(ok=not errors, errors=errors)

    # -- 提案 --------------------------------------------------------------

    def validate_proposal(self, proposal: ChangeProposal) -> ValidationOutcome:
        errors: list[str] = []
        available = self.action_report.evidence_ids()

        # 1. 必备四要素非空（§5.5.2 / §8.1.5；Pydantic min_length 已保证非空）
        if not proposal.change_content.before and not proposal.change_content.after:
            errors.append(f"提案 {proposal.proposal_id}: change_content 前后内容均为空")

        # 2. 证据关联：引用必须存在且可回查（§5.5.2）
        for evidence_id in proposal.evidence_chain:
            if evidence_id not in available:
                errors.append(f"提案 {proposal.proposal_id}: 引用了本轮不存在的证据 {evidence_id}")

        # 3. 验证方案与回滚方案（§6.3.1 校验方式）
        if not proposal.verification_recipe.strip():
            errors.append(f"提案 {proposal.proposal_id}: 缺少 verification_recipe")

        # 4. 提案不得因输出完整而直接变为已审批/已生效（§8.1.5）
        if proposal.status.value != "PENDING":
            errors.append(
                f"提案 {proposal.proposal_id}: 新生成提案状态必须为 PENDING，"
                f"实际为 {proposal.status.value}"
            )

        # 5. 范围：只允许被测知识库相关配置（proposal_type 枚举已限制）
        return ValidationOutcome(ok=not errors, errors=errors)

    def validate_output(self, output: AttributionOutput) -> ValidationOutcome:
        """§8.1.4：归因 + 全部提案都要通过校验，否则不得交给进化阶段。"""
        errors: list[str] = []
        errors.extend(self.validate_attribution(output.attribution).errors)
        for proposal in output.change_proposals:
            errors.extend(self.validate_proposal(proposal).errors)
        return ValidationOutcome(ok=not errors, errors=errors)


# ---------------------------------------------------------------------------
# 解析辅助（Parser 层）
# ---------------------------------------------------------------------------


def parse_recipe(raw: dict[str, Any]) -> EvalRecipe:
    """把 LLM 原始输出解析为 ``EvalRecipe``；结构非法抛 ``LLMOutputInvalid``。"""
    from openkb_eval.core.errors import LLMOutputInvalid

    try:
        return EvalRecipe.model_validate(raw)
    except ValidationError as exc:
        raise LLMOutputInvalid(
            f"LLM 输出的 EvalRecipe 结构非法: {exc.error_count()} 处错误",
            error_code="LLM_OUTPUT_INVALID",
            detail={"errors": exc.errors(include_url=False)},
        ) from exc


def parse_attribution_output(raw: dict[str, Any]) -> AttributionOutput:
    """把 LLM 原始输出解析为 ``AttributionOutput``；结构非法抛 ``LLMOutputInvalid``。"""
    from openkb_eval.core.errors import LLMOutputInvalid

    try:
        return AttributionOutput.model_validate(raw)
    except ValidationError as exc:
        raise LLMOutputInvalid(
            f"LLM 输出的 AttributionOutput 结构非法: {exc.error_count()} 处错误",
            error_code="LLM_OUTPUT_INVALID",
            detail={"errors": exc.errors(include_url=False)},
        ) from exc


__all__ = [
    "AttributionValidator",
    "PlanValidator",
    "ValidationOutcome",
    "parse_attribution_output",
    "parse_recipe",
]
