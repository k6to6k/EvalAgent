"""① 感知阶段（Perception）。

依据 v3.2 §2、§8.1.1、§8.1.9：
- 本阶段**由确定性代码执行**：不调用 LLM、不调用 Probe、不计算正式指标、不分析根因。
- 执行顺序（§2.5.1）：识别触发来源 → 读取指标与已生效规则 → 就绪/可比/样本检查 →
  执行规则 → 创建或合并 ``Incident``，或记录明确的未触发 / 异常状态 → 持久化交接。
- 规则执行约束（§2.4.1）：配置缺失 / 无效 / 求值异常必须显式记录错误，**不得静默视为未命中**。
- 交接结果（§2.5.2）：七值 ``PerceptionOutcome`` + ``detail/reason``；
  未就绪、N/A、失败使用 ``RESULT_NOT_READY`` 并保留来源状态。

本轮实现范围：
- 真实实现：输入校验、可比性检查、样本有效性、规则求值、``Incident`` 构造、规则版本留痕；
- Mock 部分：指标序列来自 fixtures（不连 Metric），因为 Metric 尚未接入。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from openkb_eval.agent_core.errors import ConfigError, OpenKBError
from openkb_eval.agent_core.models import (
    AgentRunTerminalState,
    Executor,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    PerceptionOutcome,
    PerceptionResult,
    RuleResult,
    StageName,
    TriggerType,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.incident_merge import (
    IncidentMergeConflict, IncidentResolution, IncidentStore, MatchedTrigger,
    metric_drop_keys,
)
from openkb_eval.evolve.incident_validation import validate_incident_window
from openkb_eval.evolve.rules import MetricSample, RuleSet, evaluate_rule
from openkb_eval.evolve.stages.base import StageOutcome


# 阶段交接使用三值就绪状态；上游原始状态另存 source_status。
_HANDOFF_RESULT_STATUS_BY_SOURCE = {
    "NOT_READY": "PENDING",
    "N_A": "N_A",
    "FAILED": "FAILED",
}


@dataclass(frozen=True)
class PerceptionInput:
    """感知输入：指标序列 + 触发信息（对应 §2.2.1 输入来源）。

    ``is_mock`` 标注数据来源（真实 Metric 接入后应传 ``False``）。注意：运行记录里的
    ``mock_boundary`` 取自 ``RunContext.is_mock``（由主控声明整轮性质），本字段只描述输入来源。
    """

    target_id: str
    metric_samples: tuple[MetricSample, ...]
    # 触发来源必须由调用方明确给出；不能把漏传误判为指标劣化。
    trigger_type: TriggerType
    is_mock: bool = True

    def normalized_trigger_type(self) -> TriggerType:
        """将合法的枚举或线协议字符串统一为建单使用的枚举。"""
        if not isinstance(self.trigger_type, str):
            raise ValueError("trigger_type 必须是已定义的触发类型")
        return TriggerType(self.trigger_type)


class UnsupportedTriggerError(OpenKBError):
    """非 metric_drop 入口缺少专属输入时，由主控决定对外拒绝方式。"""


class IncidentPersistenceError(OpenKBError):
    """事件无法可靠持久化；交由主控按原有错误路径裁决终态。"""


def _tail(sample: MetricSample, periods: int) -> MetricSample:
    """Keep rule evidence anchored to the actual points in its evaluation window."""
    columns = (
        "periods", "values", "sample_sizes", "point_dataset_versions", "point_metric_versions",
        "result_statuses", "batch_ids", "status_reasons", "point_computed_ats", "point_ci_lowers",
        "point_ci_uppers", "point_comparison_issues", "point_comparison_keys", "point_evidence_refs",
        "point_comparison_series", "point_fingerprints", "point_targets", "point_record_kinds",
        "point_source_statuses",
        "point_reportable", "point_qualification_reasons", "point_sample_eligible",
        "point_coverage_complete", "point_invalid_evidence_refs", "point_evidence_issues",
    )
    selected = {column: getattr(sample, column)[-periods:] for column in columns}
    if sample.point_evidence_refs:
        selected["evidence_refs"] = tuple(dict.fromkeys(
            ref for refs in selected["point_evidence_refs"] for ref in refs
        ))
    return replace(sample, **selected)


class PerceptionStage:
    """感知阶段。LLM 调用数与 Probe 调用数必须恒为 0（AG-06）。"""

    name = StageName.PERCEIVING
    executor = Executor.DETERMINISTIC

    def __init__(
        self, ruleset: RuleSet, data: PerceptionInput, *,
        incident_store: IncidentStore | None = None,
    ) -> None:
        self.ruleset = ruleset
        self.data = data
        # Mock 可省略存储以兼容独立测试；真实命中必须有持久化存储。
        self.incident_store = incident_store

    # -- 内部步骤 ---------------------------------------------------------

    def _check_comparability(self, sample: MetricSample) -> str | None:
        """逐指标检查趋势点；不同指标不要求共用同一数据集版本。"""
        if any(sample.point_comparison_issues):
            return "；".join(dict.fromkeys(reason for reason in sample.point_comparison_issues if reason))
        declared = [item for item in sample.point_comparison_series if item]
        if declared:
            if len(declared) != len(sample.point_comparison_series):
                return (
                    f"指标 {sample.metric_id} 的窗口内仅部分测点声明 comparison_series；"
                    "受控序列要求全部测点显式声明一致，退回原始语料指纹严格比较"
                )
            identities = {
                json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                for item in declared
            }
            if len(identities) > 1:
                return (
                    f"指标 {sample.metric_id} 的窗口内 comparison_series 声明不一致"
                    "（series_id/策略/版本/语料轴/授权指标不同），退回原始语料指纹严格比较"
                )
        if len({key for key in sample.point_comparison_keys if key is not None}) > 1:
            if declared and all(
                sample.metric_id not in (item.get("metric_ids") or []) for item in declared
            ):
                return (
                    f"指标 {sample.metric_id} 未列入 comparison_series.metric_ids 授权白名单，"
                    "继续按原始语料指纹严格比较"
                )
            return f"指标 {sample.metric_id} 的窗口内双指纹、范围、指标口径或生效目标线变化"
        versions = sample.point_dataset_versions or (sample.dataset_version,) * len(sample.periods)
        if any(version != sample.dataset_version for version in versions):
            return f"指标 {sample.metric_id} 的趋势序列混入不同数据集版本"
        # 可选版本缺失不阻断判断；已提供的顶层及逐点版本必须相互一致。
        metric_versions = {v for v in sample.point_metric_versions if v is not None}
        if sample.metric_version is not None:
            metric_versions.add(sample.metric_version)
        if len(metric_versions) > 1:
            return f"指标 {sample.metric_id} 的趋势序列混入不同指标计算版本"
        return None

    @staticmethod
    def _series_issue(
        sample: MetricSample, outcome: PerceptionOutcome, reason: str,
    ) -> dict[str, Any]:
        """整条不可判定序列按周期保留版本和批次，供 detail 回溯。"""
        return {
            "metric_id": sample.metric_id,
            "granularity": "series",
            **({"scope_key": sample.scope_key} if sample.scope_key is not None else {}),
            "status": outcome.value,
            "reason": reason,
            "dataset_version": sample.dataset_version,
            "metric_version": sample.metric_version,
            "periods": list(sample.periods),
            "batch_ids": list(sample.batch_ids),
            "point_dataset_versions": list(sample.point_dataset_versions
                                           or (sample.dataset_version,) * len(sample.periods)),
            "point_metric_versions": list(sample.point_metric_versions),
        }

    @staticmethod
    def _point_issue(
        sample: MetricSample, position: int, outcome: PerceptionOutcome, reason: str,
    ) -> dict[str, Any]:
        """逐点保存来源状态；业务结果不能覆盖具体指标状态和批次。"""
        issue = {
            "metric_id": sample.metric_id,
            "granularity": "point",
            **({"scope_key": sample.scope_key} if sample.scope_key is not None else {}),
            "status": outcome.value,
            "source_status": sample.result_statuses[position],
            "reason": reason,
            "period": sample.periods[position],
            "batch_id": sample.batch_ids[position] if sample.batch_ids else None,
            "dataset_version": (sample.point_dataset_versions[position]
                                if sample.point_dataset_versions else sample.dataset_version),
            "metric_version": (sample.point_metric_versions[position]
                               if sample.point_metric_versions else sample.metric_version),
        }
        handoff_status = _HANDOFF_RESULT_STATUS_BY_SOURCE.get(issue["source_status"])
        if handoff_status is not None:
            issue["result_status"] = handoff_status
        return issue

    def _finish(
        self, ctx: RunContext, outcome: PerceptionOutcome, message: str,
        rule_results: list[RuleResult] | None = None, *,
        error_code: str | None = None,
        error_detail: dict[str, Any] | None = None,
        metric_issues: list[dict[str, Any]] | None = None,
        incident: Incident | None = None,
        resolution: IncidentResolution | None = None,
        terminal_state: AgentRunTerminalState | None = AgentRunTerminalState.ABORTED,
    ) -> StageOutcome:
        """统一构造七值业务结果，并保留逐点原因与原始错误码。"""
        results = rule_results or []
        issues = list(metric_issues or [])
        # Issue 在输入检查和规则求值两个阶段产生；稳定排序只调整交接顺序。
        # 同指标逐点问题已按周期扫描顺序收集，排序不会改变其内部次序。
        metric_order = {metric_id: index for index, metric_id in enumerate(
            dict.fromkeys(sample.metric_id for sample in self.data.metric_samples)
        )}
        issues.sort(key=lambda issue: metric_order.get(issue["metric_id"], len(metric_order)))
        detail: dict[str, Any] = {"metric_issues": issues}
        scoped = [s for s in self.data.metric_samples if s.scope_key is not None]
        unassessed_scopes: list[dict[str, Any]] = []
        if scoped:
            detail["rules_review_pending"] = self.ruleset.review_pending
            unassessed_scopes = [{
                "metric_id": s.metric_id, "scope_key": s.scope_key,
            } for s in scoped
                if not any(r.metric_id == s.metric_id and r.scope_key == s.scope_key
                           for r in results)]
            detail["unassessed_scopes"] = unassessed_scopes
            detail["rule_coverage"] = [{
                "metric_id": s.metric_id, "scope_key": s.scope_key,
                "periods_available": len(s.periods),
                "latest_valid_count": s.sample_sizes[-1] if s.sample_sizes else None,
                "latest_value": s.values[-1] if s.values else None,
                "latest_ci": [
                    s.point_ci_lowers[-1] if s.point_ci_lowers else None,
                    s.point_ci_uppers[-1] if s.point_ci_uppers else None,
                ],
                "latest_target": s.point_targets[-1] if s.point_targets else None,
                "latest_fingerprint": s.point_fingerprints[-1] if s.point_fingerprints else None,
                "latest_record_kind": s.point_record_kinds[-1] if s.point_record_kinds else None,
                "latest_source_status": s.point_source_statuses[-1] if s.point_source_statuses else None,
                "latest_reportable": s.point_reportable[-1] if s.point_reportable else None,
                "latest_qualification_reason": (
                    s.point_qualification_reasons[-1] if s.point_qualification_reasons else None
                ),
                "latest_sample_eligible": (
                    s.point_sample_eligible[-1] if s.point_sample_eligible else None
                ),
                "latest_coverage_complete": (
                    s.point_coverage_complete[-1] if s.point_coverage_complete else None
                ),
                "latest_invalid_evidence_refs": (
                    list(s.point_invalid_evidence_refs[-1]) if s.point_invalid_evidence_refs else []
                ),
                "latest_evidence_issue": (
                    s.point_evidence_issues[-1] if s.point_evidence_issues else None
                ),
                "comparison_issues": [i for i in s.point_comparison_issues if i],
                "active_rules": [{
                    "rule": rule.ref(), "periods_required": rule.window_periods,
                    "min_sample_size": rule.preconditions.min_sample_size,
                    "threshold_type": rule.threshold_type.value,
                    "require_formal": rule.preconditions.require_formal,
                    "require_reportable": rule.preconditions.require_reportable,
                    "require_ci_confirmation": rule.preconditions.require_ci_confirmation,
                } for rule in self.ruleset.active_for(s.metric_id)],
                "evaluated": any(r.metric_id == s.metric_id and r.scope_key == s.scope_key
                                 for r in results),
            } for s in scoped]
        matching_issues = [issue for issue in issues if issue["status"] == outcome.value]
        if matching_issues:
            first = matching_issues[0]
            detail.update({"metric_id": first["metric_id"], "error_reason": first["reason"]})
            if first["granularity"] == "point":
                source = first["source_status"]
                detail["batch_id"] = first["batch_id"]
                detail["source_status"] = source
                # UNCERTAIN 保留原始状态，不伪装为三值交接状态。
                handoff_status = _HANDOFF_RESULT_STATUS_BY_SOURCE.get(source)
                if handoff_status is not None:
                    detail["result_status"] = handoff_status
                detail["readiness_status"] = source if source == "NOT_READY" else None
            else:
                detail["dataset_versions"] = first["point_dataset_versions"]
                detail["metric_versions"] = first["point_metric_versions"]
                detail["affected_periods"] = first["periods"]
                if "error_kind" in first:
                    detail["error_kind"] = first["error_kind"]
        if outcome is PerceptionOutcome.INSUFFICIENT_SAMPLE:
            insufficient = next((r for r in results if r.status in {
                "INSUFFICIENT_SAMPLE", "INSUFFICIENT_BASELINE"}), None)
            detail["insufficiency_kind"] = (
                "BASELINE" if insufficient is not None
                and insufficient.status == "INSUFFICIENT_BASELINE" else "SAMPLE_SIZE"
            )
            if insufficient is not None:
                detail["metric_id"] = insufficient.metric_id
                detail["rule_ref"] = f"{insufficient.rule_id}@{insufficient.rule_version}"
                source = next((s for s in self.data.metric_samples
                               if s.metric_id == insufficient.metric_id
                               and s.scope_key == insufficient.scope_key), None)
                rule = next((r for r in self.ruleset.rules
                             if r.rule_id == insufficient.rule_id
                             and r.rule_version == insufficient.rule_version), None)
                if source is not None and rule is not None:
                    detail["min_sample_size"] = rule.preconditions.min_sample_size
                    effective = _tail(source, rule.window_periods) if source.scope_key else source
                    detail["actual_sample_size"] = min(
                        (count for count in effective.sample_sizes if count is not None), default=None)
                    detail["required_periods"] = rule.window_periods
                    detail["actual_periods"] = len(effective.periods)
                    if source.scope_key is not None:
                        detail["scope_key"] = source.scope_key
        if outcome is PerceptionOutcome.RULE_CONFIG_ERROR and not matching_issues:
            failed = next((r for r in results if r.status == "EVALUATION_ERROR"), None)
            if failed is not None:
                detail.update({"rule_id": failed.rule_id, "error_kind": "EVALUATION_ERROR",
                               "location": f"{failed.rule_id}@{failed.rule_version}"})
        if error_detail:
            detail.update(error_detail)
        if error_code is not None:
            detail["error_kind"] = error_code
        # 实际持久化结果属于感知详情；同时保留既有 StageOutcome.extra 接点。
        # 缺少 resolution 时只记未持久化，不猜测 created/replayed/merged。
        if incident is not None:
            detail = dict(detail)
            detail["incident_persisted"] = resolution is not None
            if resolution is not None:
                detail["incident_resolution"] = resolution.disposition
        result = PerceptionResult(
            outcome=outcome, detail=detail, reason=message,
            incident=incident, rule_results=results,
        )
        # 每轮重新感知：本轮未建单（NO_INCIDENT / 不可比 / 样本不足等）时必须清空
        # 上一轮遗留的 ``ctx.incident``，否则运行记录里的感知快照与 ctx 会不一致
        # （capture_perception 按「快照 incident == ctx.incident」校验会判为非法）。
        if incident is None:
            ctx.incident = None
        # 下游（规划 / 运行记录）读取同一份七值结果，不依赖阶段 extra 的序列化副本。
        ctx.perception = result
        extra = {
            "rules_version": self.ruleset.rules_version,
            "rules_is_example": self.ruleset.is_example,
            "input_is_mock": self.data.is_mock,
            "batch_ids": list(dict.fromkeys(b for s in self.data.metric_samples for b in s.batch_ids)),
            "evidence_refs": list(dict.fromkeys(r for s in self.data.metric_samples for r in s.evidence_refs)),
            "metric_inputs": [{
                "metric_id": s.metric_id, "metric_version": s.metric_version,
                "dataset_version": s.dataset_version,
                **({"scope_key": s.scope_key} if s.scope_key is not None else {}),
                "periods": list(s.periods),
                "point_metric_versions": list(s.point_metric_versions),
                "point_dataset_versions": list(s.point_dataset_versions),
                "result_statuses": list(s.result_statuses),
                "status_reasons": list(s.status_reasons),
                "batch_ids": list(s.batch_ids),
                "point_computed_ats": [v.isoformat() if v is not None else None
                                       for v in s.point_computed_ats],
                "point_ci_lowers": list(s.point_ci_lowers),
                "point_ci_uppers": list(s.point_ci_uppers),
                "point_targets": list(s.point_targets),
                "point_fingerprints": list(s.point_fingerprints),
                "point_record_kinds": list(s.point_record_kinds),
                "point_source_statuses": list(s.point_source_statuses),
                "point_reportable": list(s.point_reportable),
                "point_qualification_reasons": list(s.point_qualification_reasons),
                "point_sample_eligible": list(s.point_sample_eligible),
                "point_coverage_complete": list(s.point_coverage_complete),
                "point_invalid_evidence_refs": [list(v) for v in s.point_invalid_evidence_refs],
                "point_evidence_issues": list(s.point_evidence_issues),
            } for s in self.data.metric_samples],
            "unassessed_metric_ids": [s.metric_id for s in self.data.metric_samples
                                      if not any(r.metric_id == s.metric_id for r in results)],
            "unassessed_scopes": unassessed_scopes,
            # 保留每条未参与规则判定的序列及原因；单个阶段状态无法表达混合指标结果。
            "metric_issues": issues,
            "perception": result.model_dump(mode="json"),
        }
        if incident is not None:
            extra["incident_ref"] = incident.incident_id
            extra["incident_persisted"] = resolution is not None
            if resolution is not None:
                extra["incident_resolution"] = resolution.disposition
        for issue in issues:
            ctx.add_note("perception", issue["reason"], metric_id=issue["metric_id"],
                         error_code=issue["status"])
        if terminal_state is AgentRunTerminalState.ABORTED:
            # 阶段业务结果与底层错误类型分别记录，便于定位具体校验失败原因。
            ctx.add_note("perception", message, error_code=error_code or outcome.value)
        return StageOutcome(stage=self.name, status=outcome.value,
                            terminal_state=terminal_state, message=message, extra=extra)

    def _build_incident(
        self, ctx: RunContext, samples: list[MetricSample], refs: list[str], reasons: list[str]
    ) -> Incident:
        window: list[MetricWindowEntry] = []
        for sample in samples:
            batches = set(sample.batch_ids)
            window.append(
                MetricWindowEntry(
                    metric_id=sample.metric_id,
                    dataset_version=sample.dataset_version,
                    scope_key=sample.scope_key,
                    # 窗口版本未提供时保留 null，不从其他逐点版本推算。
                    metric_version=sample.metric_version,
                    # 多批次窗口只在逐点记录批次；不能虚构统一窗口批次。
                    batch_id=next(iter(batches)) if len(batches) == 1 else None,
                    points=[
                        MetricPoint(period=p, value=v, sample_size=s,
                                    batch_id=sample.batch_ids[i] if sample.batch_ids else None,
                                    computed_at=(sample.point_computed_ats[i]
                                                 if sample.point_computed_ats else None),
                                    ci_lower=(sample.point_ci_lowers[i]
                                              if sample.point_ci_lowers else None),
                                    ci_upper=(sample.point_ci_uppers[i]
                                              if sample.point_ci_uppers else None))
                        for i, (p, v, s) in enumerate(zip(
                            sample.periods, sample.values, sample.sample_sizes, strict=True
                        ))
                    ],
                )
            )
        metric_ids = list(dict.fromkeys(s.metric_id for s in samples))
        # §8.1.1：summary 由确定性代码生成，不由 LLM 编造
        summary = "；".join(reasons) if reasons else "命中劣化规则"
        return Incident(
            # 事件按业务事实标识，不按轮次标识：多轮诊断每轮重新感知时，
            # 第 2 轮命中同一业务键应并入第 1 轮的事件（disposition=merged），
            # 若把轮次键写进 incident_id，同一劣化会被拆成多个事件。
            incident_id=f"INC-{ctx.run_id}",
            target_id=ctx.target_id,
            # 建单沿用入口校验后的同一归一化规则，避免原始字符串流入事件。
            trigger_type=self.data.normalized_trigger_type(),
            triggered_at=ctx.trigger_time,
            metric_ids=metric_ids,
            metric_window=window,
            dataset_versions=sorted({s.dataset_version for s in samples}),
            rule_refs=list(dict.fromkeys(refs)),
            summary=summary,
            evidence_refs=list(dict.fromkeys(ref for sample in samples for ref in sample.evidence_refs)),
            capability_snapshot_ref=None,
            status=IncidentStatus.OPEN,
        )

    # -- 主流程 -----------------------------------------------------------

    def run(self, ctx: RunContext) -> StageOutcome:
        if not self.data.target_id or self.data.target_id != ctx.target_id:
            return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, "感知输入与运行目标不一致")
        # 优先级：目标错误 > 非法类型 > 合法但未接入的类型 > 指标分支的 Mock 边界。
        try:
            trigger_type = self.data.normalized_trigger_type()
        except ValueError:
            return self._finish(ctx, PerceptionOutcome.INPUT_INVALID,
                                "trigger_type 不是已定义的触发类型",
                                error_detail={"field": "trigger_type"})
        if trigger_type is not TriggerType.METRIC_DROP:
            # scheduled/manual/ci 需要调度、授权或 T0 升级上下文；接口未定前不能复用劣化规则建单。
            raise UnsupportedTriggerError(
                f"触发类型 {trigger_type.value} 缺少专属校验输入",
                error_code="UNSUPPORTED_TRIGGER", request_id=ctx.run_id,
            )
        # 只有「输入与规则」必须真实；``self.data.is_mock`` 仅标注感知输入来源，
        # 它与整轮性质 ``ctx.is_mock`` 是两个层次，不能拿它把真实运行一律判成配置错误。
        if not ctx.is_mock and (self.ruleset.is_example
                                or any(s.is_mock for s in self.data.metric_samples)):
            return self._finish(ctx, PerceptionOutcome.RULE_CONFIG_ERROR,
                                "真实运行不能使用模拟指标或示例劣化规则")
        samples = list(self.data.metric_samples)
        if not samples:
            return self._finish(ctx, PerceptionOutcome.RESULT_NOT_READY, "没有可判定的指标序列")

        # 1. 逐指标检查：单项不可判定只排除该序列，不能遮蔽其他有效指标的命中。
        eligible_samples: list[MetricSample] = []
        metric_issues: list[dict[str, Any]] = []
        seen_windows = set()
        unscoped_metrics = set()
        for sample in samples:
            try:
                sample.validate()
            except ConfigError as exc:
                position = exc.detail.get("position")
                if type(position) is int and 0 <= position < len(sample.periods):
                    metric_issues.append(self._point_issue(
                        sample, position, PerceptionOutcome.INPUT_INVALID, exc.message))
                return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, exc.message,
                                    error_code=exc.error_code, error_detail=exc.detail,
                                    metric_issues=metric_issues)
            if sample.target_id is not None and sample.target_id != ctx.target_id:
                return self._finish(ctx, PerceptionOutcome.INPUT_INVALID,
                                    f"指标 {sample.metric_id} 的 target_id 与运行目标不一致")
            if sample.window_key in seen_windows:
                return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, "感知输入包含重复分项窗口")
            seen_windows.add(sample.window_key)
            if sample.scope_key is not None:
                eligible_samples.append(sample)
                continue
            if sample.metric_id in unscoped_metrics:
                return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, "指标重复且无明确分项范围")
            unscoped_metrics.add(sample.metric_id)
            incomparable = self._check_comparability(sample)
            if incomparable:
                metric_issues.append(self._series_issue(
                    sample, PerceptionOutcome.COMPARISON_INVALID, incomparable))
                continue
            statuses = sample.result_statuses or ("MEASURABLE",) * len(sample.periods)
            issue_count = len(metric_issues)
            # 按原始周期顺序记录 N/A、失败或未就绪，避免混合问题被阶段状态覆盖。
            for position, status in enumerate(statuses):
                if status in {"NOT_READY", "FAILED", "N_A", "UNCERTAIN"}:
                    reason = sample.status_reasons[position] if sample.status_reasons else None
                    detail = f"：{reason}" if reason else ""
                    metric_issues.append(self._point_issue(
                        sample, position, PerceptionOutcome.RESULT_NOT_READY,
                        f"指标 {sample.metric_id} 存在 {status} 结果{detail}"))
            if len(metric_issues) == issue_count:
                eligible_samples.append(sample)

        # 2. 执行已生效规则（只有 enabled 且适用于该指标的规则会被选中）
        rule_results: list[RuleResult] = []
        matched_rules = []
        matched_samples: dict[tuple[str, str, str | None], MetricSample] = {}
        matched_reasons: list[str] = []
        matched_triggers: list[MatchedTrigger] = []
        for series in eligible_samples:
            active = self.ruleset.active_for(series.metric_id)
            if not active:
                issue = self._series_issue(
                    series, PerceptionOutcome.RULE_CONFIG_ERROR,
                    f"指标 {series.metric_id} 没有适用的已启用规则")
                issue["error_kind"] = "NO_APPLICABLE_RULE"
                metric_issues.append(issue)
                continue
            for rule in active:
                sample = series if series.scope_key is None else _tail(series, rule.window_periods)
                if series.scope_key is not None:
                    incomparable = self._check_comparability(sample)
                    if incomparable:
                        metric_issues.append(self._series_issue(
                            sample, PerceptionOutcome.COMPARISON_INVALID, incomparable))
                    unavailable = [i for i, status in enumerate(sample.result_statuses)
                                   if status != "MEASURABLE"]
                    metric_issues.extend(self._point_issue(
                        sample, i, PerceptionOutcome.RESULT_NOT_READY,
                        (sample.status_reasons[i] if sample.status_reasons else None)
                        or sample.result_statuses[i],
                    ) for i in unavailable)
                    if incomparable or unavailable:
                        continue
                try:
                    result = evaluate_rule(rule, sample)
                    if sample.scope_key is not None:
                        result = result.model_copy(update={"scope_key": sample.scope_key})
                except Exception as exc:
                    # 单条规则求值失败必须留下规则身份与错误类型，且不可当作未命中。
                    rule_results.append(RuleResult(rule_id=rule.rule_id,
                        rule_version=rule.rule_version, matched=False, metric_id=sample.metric_id,
                        status="EVALUATION_ERROR", reason=f"{type(exc).__name__}: {exc}"))
                    return self._finish(ctx, PerceptionOutcome.RULE_CONFIG_ERROR,
                                        f"规则 {rule.ref()} 求值失败", rule_results,
                                        error_code=exc.error_code if isinstance(exc, OpenKBError) else None,
                                        error_detail=exc.detail if isinstance(exc, OpenKBError) else None,
                                        metric_issues=metric_issues)
                rule_results.append(result)
                if result.status == "COMPARISON_INVALID":
                    metric_issues.append(self._series_issue(
                        sample, PerceptionOutcome.COMPARISON_INVALID, result.reason))
                # 已准入的 metric_drop 规则只支持建单；命中即构造 Incident。
                if result.matched:
                    matched_rules.append(rule)
                    existing = matched_samples.get(sample.window_key)
                    if existing is None or len(existing.periods) < len(sample.periods):
                        matched_samples[sample.window_key] = sample
                    matched_reasons.append(f"{rule.rule_id}: {result.reason}")
                    # 规则尾窗才是本次触发窗口；较长样本的首期不参与建键。
                    matched_triggers.append(MatchedTrigger(
                        metric_id=sample.metric_id,
                        dataset_version=sample.dataset_version,
                        rule_ref=rule.ref(),
                        window_start=sample.periods[-rule.window_periods],
                        scope_key=sample.scope_key,
                    ))

        if not rule_results:
            # 共享库常包含规则覆盖范围外的辅助指标。优先报告有规则分项的阻断原因。
            first = metric_issues[0]
            if all(s.scope_key is not None for s in eligible_samples):
                first = next((issue for issue in metric_issues
                              if issue.get("error_kind") != "NO_APPLICABLE_RULE"), first)
            return self._finish(ctx, PerceptionOutcome(first["status"]), first["reason"],
                                metric_issues=metric_issues)

        if not matched_rules:
            statuses = {r.status for r in rule_results}
            if "INSUFFICIENT_SAMPLE" in statuses:
                outcome = PerceptionOutcome.INSUFFICIENT_SAMPLE
            elif "INSUFFICIENT_BASELINE" in statuses:
                outcome = PerceptionOutcome.INSUFFICIENT_SAMPLE
            elif "RESULT_NOT_READY" in statuses:
                outcome = PerceptionOutcome.RESULT_NOT_READY
            else:
                # 已成功求值的规则若只是未命中，无适用规则的辅助指标只保留在
                # metric_issues，不能把正常结论升级为 RULE_CONFIG_ERROR。
                # 仅有适用规则的资格/可比性/未就绪问题才阻断本轮。
                blocking_issues = [
                    issue for issue in metric_issues
                    if issue.get("error_kind") != "NO_APPLICABLE_RULE"
                    and self.ruleset.active_for(issue.get("metric_id", ""))
                ]
                outcome = (PerceptionOutcome(blocking_issues[0]["status"])
                           if blocking_issues else PerceptionOutcome.NO_INCIDENT)
            terminal = AgentRunTerminalState.NO_INCIDENT if outcome is PerceptionOutcome.NO_INCIDENT else AgentRunTerminalState.ABORTED
            reasons = [r.reason for r in rule_results]
            reasons.extend(
                issue["reason"] for issue in metric_issues
                if outcome is not PerceptionOutcome.NO_INCIDENT
                or (issue.get("error_kind") != "NO_APPLICABLE_RULE"
                    and self.ruleset.active_for(issue.get("metric_id", "")))
            )
            message = "；".join(reasons)
            return self._finish(ctx, outcome, message, rule_results,
                                metric_issues=metric_issues, terminal_state=terminal)

        # 预演允许查看真实点的判定结果，但不能进入正式建单或模型调用。
        if self.ruleset.review_pending and not ctx.is_mock:
            return self._finish(ctx, PerceptionOutcome.RULE_CONFIG_ERROR,
                                "待评审规则命中，已阻止正式建单", rule_results,
                                error_code="RULE_REVIEW_PENDING", metric_issues=metric_issues)

        # 3. 校验命中窗口，再以确定性键原子解析事件；只交接已提交的事件。
        incident = self._build_incident(
            ctx, list(matched_samples.values()), [r.ref() for r in matched_rules], matched_reasons
        )
        try:
            validate_incident_window(incident, matched_triggers, matched_rules, matched_samples)
        except ConfigError as exc:
            return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, exc.message,
                                rule_results, error_code=exc.error_code,
                                error_detail=exc.detail, metric_issues=metric_issues)

        resolution = None
        if not ctx.is_mock and (self.incident_store is None
                                or not self.incident_store.durable):
            error = IncidentPersistenceError(
                "真实感知命中缺少可持久化的 Incident 存储",
                request_id=ctx.run_id, error_code="INCIDENT_STORE_MISSING",
            )
            ctx.add_note("perception", error.message, error_code=error.error_code)
            raise error
        if self.incident_store is not None:
            try:
                keys = metric_drop_keys(ctx.target_id, tuple(matched_triggers))
                resolution = self.incident_store.resolve(
                    # 轮次幂等键：第 2 轮必须用自己的键，否则会被判为重放并返回上一轮事件。
                    incident, keys=keys, run_id=ctx.perception_key or ctx.run_id,
                    validate_resolved=lambda resolved: validate_incident_window(
                        resolved, matched_triggers, matched_rules, matched_samples,
                    ),
                )
                incident = resolution.incident
            except ConfigError as exc:
                return self._finish(ctx, PerceptionOutcome.INPUT_INVALID, exc.message,
                                    rule_results, error_code=exc.error_code,
                                    error_detail=exc.detail, metric_issues=metric_issues)
            except (IncidentMergeConflict, sqlite3.Error, OSError, ValueError) as exc:
                code = ("INCIDENT_MERGE_CONFLICT" if isinstance(exc, IncidentMergeConflict)
                        else "INCIDENT_PERSISTENCE_FAILED")
                ctx.add_note("perception", "Incident 持久化失败", error_code=code,
                             cause=type(exc).__name__)
                raise IncidentPersistenceError(
                    "Incident 持久化失败", request_id=ctx.run_id, error_code=code,
                    detail={"cause": type(exc).__name__},
                ) from exc
        ctx.incident = incident
        message = (f"命中 {len(matched_rules)} 条建单规则，创建 Incident {incident.incident_id}"
                   if resolution is None else
                   f"命中 {len(matched_rules)} 条建单规则，Incident {incident.incident_id}："
                   f"{resolution.disposition}")
        return self._finish(ctx, PerceptionOutcome.INCIDENT,
                            message,
                            rule_results, metric_issues=metric_issues,
                            incident=incident, resolution=resolution, terminal_state=None)


__all__ = ["IncidentPersistenceError", "PerceptionInput", "PerceptionStage",
           "UnsupportedTriggerError"]
