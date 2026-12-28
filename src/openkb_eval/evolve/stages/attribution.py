"""④ 归因阶段（Attribution）。

依据 v3.0 §5：
- 输入：指标结果、取证证据、变更记录；归因分析者**不直接调用工具**（§5.2.1）。
- 输出：``Attribution`` + ``ChangeProposal[]``（0–N 张），二者同属本阶段产物（§5.1、§8.1.4）。
- 证据不足且仍有合理补查方向时，输出 ``INSUFFICIENT_EVIDENCE`` 并给出补查目标
  ``proposed_checks``（§5.3.2）。
- 确定性校验：根因类别、证据非空、证据 ID 可回查、事实与假设分离。
- LLM 失败 / 预算耗尽：保留行动阶段证据，不得伪造根因或提案（§5.6）。

本轮实现：Mock LLM 返回预置归因 → Parser → AttributionValidator →
证据不足时以 ``INSUFFICIENT_EVIDENCE`` 结束，证据充分时进入进化阶段。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from openkb_eval.agent_core.errors import LLMBudgetExceeded, LLMOutputInvalid
from openkb_eval.evolve.context_builder import build_attribution_context, build_evidence_index
from openkb_eval.agent_core.models import (
    ActionReport,
    AgentRunTerminalState,
    Attribution,
    AttributionOutput,
    AttributionStatus,
    EvidenceChainEntry,
    Executor,
    RootCauseClass,
    StageName,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import LLMCallFailed
from openkb_eval.evolve.llm.mock_client import TASK_ATTRIBUTE_INCIDENT
from openkb_eval.evolve.stages.attribution_prompt import (
    ATTRIBUTION_SYSTEM_PROMPT,
    build_attribution_user_prompt,
)
from openkb_eval.evolve.stages.base import StageOutcome
from openkb_eval.evolve.validator import (
    ROOT_CAUSE_EVIDENCE_HINTS,
    _ROOT_CAUSE_SUPPORTING_SOURCES,
    AttributionValidator,
    parse_attribution_output,
)

#: 归因者系统提示词（内容见 ``attribution_prompt.py``）。保留此名以兼容既有导入。
ATTRIBUTION_PROMPT = ATTRIBUTION_SYSTEM_PROMPT


@dataclass(frozen=True)
class AttributionInput:
    """归因阶段可见信息（§5.2.1）。

    刻意不提供：原始金标样本、被测系统内部数据库、工具调用能力。
    """

    change_log_summary: str = ""
    #: ``attribution`` 中由系统给定的固定字段（如 ``attribution_id``）；
    #: 为空时取 ``ATTR-{run_id}``。模型不得改写这些字段。
    attribution_id: str = ""
    #: 已授权的 (proposal_type, target_component) 清单；非空时提案只能命中其中之一。
    #: 这是「按权限限制归因输入」（§5.3.1 第 1 步），不是让模型猜授权边界。
    authorized_targets: tuple[tuple[str, str], ...] = ()
    #: 目标当前真实配置状态（确定性代码读取），供归因提示词注入；``None`` 表示不可读。
    #: 提案 before 必须据此取值，严禁从证据数量推断（G3 整改）。
    target_state: dict[str, Any] | None = None
    #: 固定评测口径 K_BY_METRIC（如 recall@5=5、nDCG=10），只读参考，不得修改。
    evaluation_k: dict[str, int] | None = None
    #: 真实状态元数据（目标 ID / 状态来源 / 状态版本），供可追溯与 B 侧签前漂移校验。
    state_meta: dict[str, Any] | None = None
    #: 已确认可获得的逐题结果（条件性输入；部分指标不提供）。缺省时不注入、不报错。
    evaluation_details: list[dict[str, Any]] | None = None


def attribution_skeleton(attribution_id: str, incident_ref: str) -> dict[str, Any]:
    """由系统决定的归因固定字段；语义字段（假设、证据、状态）留给模型判断。"""
    return {"attribution_id": attribution_id, "incident_ref": incident_ref}


def assign_check_ids(attribution: Attribution, round_no: int) -> Attribution:
    """A2-2：Python 生成 check_id，校验 ``target``/``expected_evidence`` 非空后序列化。

    契约（项目记录 4.1.4）：
    - ``check_id`` 由 Python 生成，当前运行内跨轮唯一，格式 ``R{round}-CHK-{n}``；
    - ``target``/``expected_evidence`` 必填（LLM）；``tool`` 可选建议；
    - 非法 JSON、缺必要字段、空泛建议不作为有效取证任务（移除，保留 missing_evidence）；
    - 无有效任务时 ``needs_further_probe`` 置 False，避免无目的继续循环。
    - 结果写回 ``proposed_checks: list[str]``（JSON 字符串），保持现有公共字段与数据库契约。
    """
    normalized: list[str] = []
    for raw in attribution.proposed_checks:
        try:
            obj = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue  # 旧自由文本 / 非法 JSON：不作为有效取证任务
        if not isinstance(obj, dict):
            continue
        # A2-3 收尾：target / expected_evidence 必须为非空字符串（严格类型）。
        target = obj.get("target")
        expected = obj.get("expected_evidence")
        if not isinstance(target, str) or not target.strip():
            continue  # 缺必要字段 / 空泛建议 / 类型非法
        if not isinstance(expected, str) or not expected.strip():
            continue
        item: dict[str, Any] = {
            "check_id": f"R{round_no}-CHK-{len(normalized) + 1:02d}",
            "target": target.strip(),
            "expected_evidence": expected.strip(),
        }
        # tool 为可选建议，仅接受非空字符串；非法类型直接丢弃，最终工具由规划校验。
        tool = obj.get("tool")
        if isinstance(tool, str) and tool.strip():
            item["tool"] = tool.strip()
        normalized.append(json.dumps(item, ensure_ascii=False))
    if normalized:
        return attribution.model_copy(update={"proposed_checks": normalized})
    return attribution.model_copy(update={"proposed_checks": [], "needs_further_probe": False})


def _template_rule_attribution(
    action_report: ActionReport, attribution_id: str, incident_ref: str,
) -> Attribution:
    """REQ-F-07 / REQUIREMENTS L319：LLM 调用失败时回退到模板规则归因。

    确定性代码用 ``ROOT_CAUSE_EVIDENCE_HINTS`` 的关键词匹配行动证据（仅
    ``PROBE_RAW`` / ``METRIC_RESULT`` 来源），给出候选根因线索。关键词匹配只是
    ``AttributionValidator`` 同口径的**必要性**检查，不构成语义确认，因此回退
    归因的 status 恒为 ``INSUFFICIENT_EVIDENCE``（命中候选）或 ``UNRESOLVED``
    （无命中），绝不以模板规则冒充「充分证据」；回退不生成任何提案。
    """
    hits: dict[str, int] = {}
    chain: list[EvidenceChainEntry] = []
    for ref in action_report.evidence:
        if ref.source not in _ROOT_CAUSE_SUPPORTING_SOURCES:
            continue
        # A2-1 语义：事实由 summary 承载；supports 已不再填计划预期，根因线索只看 summary。
        text = f"{ref.summary or ''}"
        for root_cause, keywords in ROOT_CAUSE_EVIDENCE_HINTS.items():
            if any(keyword in text for keyword in keywords):
                hits[root_cause] = hits.get(root_cause, 0) + 1
                chain.append(EvidenceChainEntry(
                    evidence_id=ref.evidence_id,
                    source=ref.source,
                    locator=ref.locator,
                    supports=ref.summary,
                ))
                break  # 一条证据只归入首个命中的根因类
    if not hits:
        return Attribution(
            attribution_id=attribution_id,
            incident_ref=incident_ref,
            status=AttributionStatus.UNRESOLVED,
            root_cause_class=None,
            hypothesis="LLM 调用失败，模板规则回退：行动证据未命中任何根因类别的关键词",
            evidence_chain=[],
            missing_evidence=["LLM 调用失败且行动证据不足以进行模板规则归因"],
            confidence_note="template_rule_fallback",
            needs_further_probe=True,
            proposed_checks=["模型服务恢复后重新归因"],
        )
    candidate = max(hits, key=lambda k: hits[k])
    return Attribution(
        attribution_id=attribution_id,
        incident_ref=incident_ref,
        status=AttributionStatus.INSUFFICIENT_EVIDENCE,
        root_cause_class=RootCauseClass(candidate),
        hypothesis=(
            f"LLM 调用失败，模板规则回退：证据关键词命中 {candidate} 类"
            f"（{hits[candidate]} 条，仅线索未确认）"
        ),
        evidence_chain=chain,
        missing_evidence=["LLM 调用失败，模板规则归因仅给出候选根因，未经语义确认"],
        confidence_note="template_rule_fallback",
        needs_further_probe=True,
        proposed_checks=["模型服务恢复后重新归因以确认根因"],
    )


#: 覆盖：把「证据撑不住根因」的归因改写为证据不足。只在这类错误上启用——
#: 提案字段缺失、hypothesis 为空等结构性问题仍按原路径整体拒绝。
#: 保留原 `hypothesis`（它是「模型原本怎么想」）与证据链，只是不再声称充分。
_ROOT_CAUSE_MISMATCH_PREFIX = "根因 "


def build_degraded_output(
    output: AttributionOutput, errors: list[str]
) -> AttributionOutput | None:
    """证据撑不住根因时，把归因降级为证据不足并给出补查项。

    只处理**根因对应**这一条校验错误；同时要求没有其它结构性问题，
    否则返回 ``None``，让阶段走原路径整体拒绝（不把无效输出包装成合理结论）。
    """
    root_errors = [e for e in errors if e.startswith(_ROOT_CAUSE_MISMATCH_PREFIX)]
    if not root_errors or len(root_errors) != len(errors):
        return None

    attribution = output.attribution
    original = (
        attribution.root_cause_class.value if attribution.root_cause_class else "未定"
    )
    missing = list(attribution.missing_evidence)
    missing.append(root_errors[0])
    checks = list(attribution.proposed_checks)
    checks.append(
        f"补充能够直接支撑「{original}」根因的证据（探针原始观测或指标计算结果），"
        "或在证据确实不支持该根因时改判其它类别"
    )

    degraded_attribution = attribution.model_copy(
        update={
            "status": AttributionStatus.INSUFFICIENT_EVIDENCE,
            "root_cause_class": None,
            "missing_evidence": missing,
            "needs_further_probe": True,
            "proposed_checks": checks,
        }
    )
    return AttributionOutput(
        attribution=degraded_attribution, change_proposals=[]
    )


def merge_skeleton(raw: Any, skeleton: dict[str, Any]) -> Any:
    """把系统给定的固定字段覆盖回模型输出（模型改写也以系统为准）。

    仅处理 ``attribution`` 对象；结构不符时原样返回，交由 ``parse_attribution_output`` 报错，
    不在本函数里做类型判断之外的修补。
    """
    if not isinstance(raw, dict):
        return raw
    attribution = raw.get("attribution")
    if not isinstance(attribution, dict):
        return raw
    merged = dict(raw)
    merged["attribution"] = {**attribution, **skeleton}
    return merged


def _recipe_view(ctx: RunContext) -> dict[str, Any] | None:
    """当前轮调查计划的可读视图（``expected_evidence`` 是计划预期，不是实际证据）。"""
    if ctx.recipe is None:
        return None
    return {
        "recipe_id": ctx.recipe.recipe_id,
        "intent": ctx.recipe.intent,
        "rationale": ctx.recipe.rationale,
        "steps": [
            {
                "step_id": s.step_id,
                "tool": s.tool,
                "params": dict(s.params),
                "purpose": s.purpose,
                "expected_evidence": s.expected_evidence,
                "stop_condition": s.stop_condition,
            }
            for s in ctx.recipe.steps
        ],
    }


class AttributionStage:
    """归因阶段（LLM 节点 + 确定性校验）。"""

    name = StageName.ATTRIBUTING
    executor = Executor.LLM

    def __init__(self, client: LLMClient, data: AttributionInput | None = None) -> None:
        self.client = client
        self.data = data or AttributionInput()

    def run(self, ctx: RunContext) -> StageOutcome:
        if ctx.action_report is None or ctx.incident is None:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.ABORTED.value,
                terminal_state=AgentRunTerminalState.ABORTED,
                message="缺少行动结果或 Incident，归因阶段无法开始",
            )

        calls_before = ctx.budget.llm_calls
        incident = ctx.incident
        action_report = ctx.action_report
        skeleton = attribution_skeleton(
            self.data.attribution_id or f"ATTR-{ctx.run_id}", incident.incident_id
        )
        attr_ctx = build_attribution_context(
            ctx,
            state_meta=self.data.state_meta,
            evaluation_details=self.data.evaluation_details,
        )
        request = LLMRequest(
            task=TASK_ATTRIBUTE_INCIDENT,
            messages=(
                LLMMessage(role="system", content=ATTRIBUTION_PROMPT),
                LLMMessage(
                    role="user",
                    content=build_attribution_user_prompt(
                        incident=incident,
                        action_report=action_report,
                        change_log_summary=self.data.change_log_summary,
                        history=attr_ctx["history"],
                        attribution_skeleton=skeleton,
                        authorized_targets=self.data.authorized_targets,
                        target_state=self.data.target_state,
                        evaluation_k=self.data.evaluation_k,
                        recipe=_recipe_view(ctx),
                        state_meta=self.data.state_meta,
                        evaluation_details=self.data.evaluation_details,
                        unavailable=attr_ctx["unavailable"],
                        check_feedback=attr_ctx["check_feedback"],
                    ),
                ),
            ),
            schema_name="AttributionOutput",
            # 普通日志只记标识，不落证据正文（v3.0 §7.8.3）
            context_summary={
                "incident_ref": incident.incident_id,
                "evidence_ids": sorted(ctx.evidence_ids()),
                "round": ctx.round,
            },
        )

        try:
            response = self.client.complete(request, ctx.budget)
        except LLMCallFailed as exc:
            # 模型服务调用失败（超时/网络/HTTP 4xx/5xx）：不再直接 ABORTED，
            # 而是按 REQ-F-07 / REQUIREMENTS L319 回退到模板规则归因（确定性代码
            # 用根因关键词匹配行动证据给候选根因），保留行动阶段证据，收敛为证据
            # 不足，绝不把「模型失败」冒充成「诊断已完成」。
            ctx.add_note(
                "attribution",
                str(exc),
                error_code=exc.error_code,
                error_type=type(exc).__name__,
                detail=exc.detail,
            )
            fallback = _template_rule_attribution(
                action_report, skeleton["attribution_id"], incident.incident_id,
            )
            ctx.attribution_output = AttributionOutput(attribution=fallback, change_proposals=[])
            root_cause = fallback.root_cause_class.value if fallback.root_cause_class else "无"
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message=(
                    f"{exc.message}；已回退到模板规则归因（候选根因 {root_cause}），"
                    "保留行动阶段证据"
                ),
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={
                    "error_code": exc.error_code,
                    "detail": exc.detail,
                    "template_rule_fallback": True,
                    "candidate_root_cause": fallback.root_cause_class.value if fallback.root_cause_class else None,
                },
                signals_replan=True,
            )
        except LLMBudgetExceeded as exc:
            # 与规划阶段一致：阶段状态不再借用终态名，终态由主控统一裁决
            ctx.add_note("attribution", str(exc), error_code=exc.error_code)
            return StageOutcome(
                stage=self.name,
                status="BUDGET_EXCEEDED",
                terminal_state=AgentRunTerminalState.BUDGET_EXCEEDED,
                message=f"{exc.message}；归因不完整，已保留行动阶段证据",
                llm_calls=ctx.budget.llm_calls - calls_before,
            )

        try:
            output = parse_attribution_output(merge_skeleton(response.raw, skeleton))
        except LLMOutputInvalid as exc:
            # 结构非法不向上抛：否则会被主控映射成 PLAN_FAILED，掩盖「已执行到归因阶段」的事实。
            ctx.add_note("attribution", str(exc), error_code=exc.error_code)
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message="归因输出结构非法，本次诊断不形成结论与提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
                signals_replan=True,
            )
        # A2-2：Python 编号 + 校验补查任务（target/expected_evidence 非空），非法/空泛移除。
        output = output.model_copy(
            update={"attribution": assign_check_ids(output.attribution, ctx.round)}
        )
        validator = AttributionValidator(
            ctx.action_report,
            target_state=self.data.target_state,
            evidence_index=build_evidence_index(ctx),
        )
        outcome = validator.validate_output(output)

        if not outcome.ok:
            ctx.add_note(
                "attribution",
                "归因或提案未通过确定性校验",
                error_code="ATTRIBUTION_INVALID",
                errors=outcome.errors,
            )
            # 「证据与根因不对应」不改变模型给出的归因对象本身：只把它降级为证据不足，
            # 再走正常的补查出口，这样诊断历史里保留的是「模型原本怎么想的」。
            degraded = build_degraded_output(output, list(outcome.errors))
            if degraded is not None:
                ctx.attribution_output = degraded
                return StageOutcome(
                    stage=self.name,
                    status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                    message=(
                        "归因输出的证据不足以支撑所选根因，已降级为证据不足："
                        f"{'; '.join(outcome.errors)}"
                    ),
                    llm_calls=ctx.budget.llm_calls - calls_before,
                    extra={
                        "errors": outcome.errors,
                        "attribution": degraded.attribution.model_dump(mode="json"),
                        "degraded_from": output.attribution.model_dump(mode="json"),
                    },
                    signals_replan=True,
                )
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message=f"归因输出未通过校验: {'; '.join(outcome.errors)}",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"errors": outcome.errors},
                signals_replan=True,
            )

        # L-2 联调修复：``skeleton`` 用系统给定的 ``attribution_id`` 覆盖模型输出，
        # 但 LLM 返回的提案是照着「同一个 skeleton」写的、未必同步这一改动。
        # 进化阶段会校验 ``proposal.attribution_ref == attribution.attribution_id``，
        # 不同步就会把整批提案判为无效。这里统一对齐，保证 ④→⑤ 交接自洽。
        actual_attr_id = output.attribution.attribution_id
        if output.change_proposals:
            output = output.model_copy(
                update={
                    "change_proposals": [
                        proposal.model_copy(update={"attribution_ref": actual_attr_id})
                        if proposal.attribution_ref != actual_attr_id
                        else proposal
                        for proposal in output.change_proposals
                    ]
                }
            )

        ctx.attribution_output = output
        attribution = output.attribution

        # §5.3.2：证据不足且仍有补查方向 → **建议回边**。
        # 本阶段只给信号（status + signals_replan），是否继续下一轮由主控裁决：
        # 归因不设置 terminal_state，避免「判断」与「调度」耦合在同一字段。
        if attribution.needs_further_probe:
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message=(
                    "证据不足且存在补查方向，建议进入下一轮再取证；"
                    f"proposed_checks={attribution.proposed_checks}"
                ),
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
                signals_replan=True,
            )

        if attribution.status is not AttributionStatus.SUFFICIENT_EVIDENCE:
            # 证据冲突 / 未决：同样是「本轮未得出结论」，交主控裁决是否继续取证
            return StageOutcome(
                stage=self.name,
                status=AgentRunTerminalState.INSUFFICIENT_EVIDENCE.value,
                message=f"归因状态为 {attribution.status.value}，本次诊断不形成提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
                signals_replan=True,
            )

        if not output.change_proposals:
            # §5.3.2：有归因结论但没有可执行改进方向时，允许 0 张提案正常结束
            return StageOutcome(
                stage=self.name,
                status="ATTRIBUTED_NO_PROPOSAL",
                terminal_state=AgentRunTerminalState.COMPLETED,
                message="归因完成但没有安全、明确、可执行的改进方案，不生成提案",
                llm_calls=ctx.budget.llm_calls - calls_before,
                extra={"attribution": attribution.model_dump(mode="json")},
            )

        root_cause = (
            attribution.root_cause_class.value if attribution.root_cause_class else "UNRESOLVED"
        )
        return StageOutcome(
            stage=self.name,
            status="ATTRIBUTED",
            message=(f"归因完成（{root_cause}），生成 {len(output.change_proposals)} 张待审批提案"),
            llm_calls=ctx.budget.llm_calls - calls_before,
            extra={"attribution": attribution.model_dump(mode="json")},
        )


__all__ = ["ATTRIBUTION_PROMPT", "AttributionInput", "AttributionStage"]
