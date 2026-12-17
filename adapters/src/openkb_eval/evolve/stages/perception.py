"""① 感知阶段（Perception）。

依据 v3.0 §2：
- 本阶段**由确定性代码执行**：不调用 LLM、不调用 Probe、不计算正式指标、不分析根因。
- 执行顺序（§2.5.1）：识别触发来源 → 读取指标与已生效规则 → 就绪/可比/样本检查 →
  执行规则 → 创建或合并 ``Incident``，或记录明确的未触发 / 异常状态 → 持久化交接。
- 规则执行约束（§2.4.1）：配置缺失 / 无效 / 求值异常必须显式记录错误，**不得静默视为未命中**。
- 交接结果（§2.5.2）：``Incident`` / ``NO_INCIDENT`` / ``COMPARISON_INVALID`` /
  样本不足 / N/A / 错误。

本轮实现范围：
- 真实实现：输入校验、可比性检查、样本有效性、规则求值、``Incident`` 构造、规则版本留痕；
- Mock 部分：指标序列来自 fixtures（不连 Metric），因为 Metric 尚未接入。
"""

from __future__ import annotations

from dataclasses import dataclass

from openkb_eval.core.errors import ConfigError
from openkb_eval.core.models import (
    AgentRunTerminalState,
    Executor,
    Incident,
    IncidentStatus,
    MetricPoint,
    MetricWindowEntry,
    PerceptionOutcome,
    PerceptionResult,
    StageName,
    TriggerType,
)
from openkb_eval.evolve.context import RunContext
from openkb_eval.evolve.rules import MetricSample, RuleSet, evaluate_rule
from openkb_eval.evolve.stages.base import StageOutcome


@dataclass(frozen=True)
class PerceptionInput:
    """感知输入：指标序列 + 触发信息（对应 §2.2.1 输入来源）。

    ``is_mock`` 标注数据来源（真实 Metric 接入后应传 ``False``）。注意：运行记录里的
    ``mock_boundary`` 取自 ``RunContext.is_mock``（由主控声明整轮性质），本字段只描述输入来源。
    """

    target_id: str
    metric_samples: tuple[MetricSample, ...]
    trigger_type: TriggerType = TriggerType.METRIC_DROP
    is_mock: bool = True


class PerceptionStage:
    """感知阶段。LLM 调用数与 Probe 调用数必须恒为 0（AG-06）。"""

    name = StageName.PERCEIVING
    executor = Executor.DETERMINISTIC

    def __init__(self, ruleset: RuleSet, data: PerceptionInput) -> None:
        self.ruleset = ruleset
        self.data = data

    # -- 内部步骤 ---------------------------------------------------------

    def _check_comparability(self, sample: MetricSample) -> str | None:
        """§2.3.1：同 target / 同指标口径 / 同数据集版本才可比较。返回不通过原因。"""
        if sample.dataset_version != self.data.metric_samples[0].dataset_version:
            return (
                f"指标 {sample.metric_id} 使用数据集版本 {sample.dataset_version}，"
                f"与趋势序列版本 {self.data.metric_samples[0].dataset_version} 不一致，"
                "不得拼接为同一趋势"
            )
        periods = list(sample.periods)
        if len(set(periods)) != len(periods):
            return f"指标 {sample.metric_id} 存在重复周期，无法构成有效时间序列"
        if periods != sorted(periods):
            return f"指标 {sample.metric_id} 的周期未按时间正序排列"
        return None

    def _check_sample_sufficiency(self, sample: MetricSample, min_sample: int) -> str | None:
        """§2.3.2：样本不足不得据此判定趋势劣化（与 N/A 不等价）。"""
        if min_sample and min(sample.sample_sizes) < min_sample:
            return (
                f"指标 {sample.metric_id} 最小样本量 {min(sample.sample_sizes)} "
                f"低于规则要求 {min_sample}"
            )
        return None

    def _build_incident(
        self, ctx: RunContext, samples: list[MetricSample], refs: list[str], reasons: list[str]
    ) -> Incident:
        window: list[MetricWindowEntry] = []
        for sample in samples:
            window.append(
                MetricWindowEntry(
                    metric_id=sample.metric_id,
                    dataset_version=sample.dataset_version,
                    points=[
                        MetricPoint(period=p, value=v, sample_size=s)
                        for p, v, s in zip(
                            sample.periods, sample.values, sample.sample_sizes, strict=True
                        )
                    ],
                )
            )
        metric_ids = [s.metric_id for s in samples]
        # §8.1.1：summary 由确定性代码生成，不由 LLM 编造
        summary = "；".join(reasons) if reasons else "命中劣化规则"
        return Incident(
            incident_id=f"INC-{ctx.run_id}",
            target_id=ctx.target_id,
            trigger_type=self.data.trigger_type,
            triggered_at=ctx.trigger_time,
            metric_ids=metric_ids,
            metric_window=window,
            dataset_versions=sorted({s.dataset_version for s in samples}),
            rule_refs=refs,
            summary=summary,
            capability_snapshot_ref=None,
            status=IncidentStatus.OPEN,
        )

    # -- 主流程 -----------------------------------------------------------

    def run(self, ctx: RunContext) -> StageOutcome:
        samples = list(self.data.metric_samples)
        if not samples:
            return StageOutcome(
                stage=self.name,
                status=PerceptionOutcome.RESULT_NOT_READY.value,
                terminal_state=AgentRunTerminalState.NO_INCIDENT,
                message="没有可判定的指标序列，记录未就绪状态（不记为 NO_INCIDENT 的规则未命中）",
            )

        # 1. 可比性与有效性
        for sample in samples:
            try:
                sample.validate()
            except ConfigError as exc:
                ctx.add_note("perception", str(exc), error_code=exc.error_code)
                return StageOutcome(
                    stage=self.name,
                    status=PerceptionOutcome.RESULT_NOT_READY.value,
                    terminal_state=AgentRunTerminalState.ABORTED,
                    message=f"指标序列无效：{exc.message}",
                )
            incomparable = self._check_comparability(sample)
            if incomparable:
                ctx.add_note("perception", incomparable, error_code="COMPARISON_INVALID")
                return StageOutcome(
                    stage=self.name,
                    status=PerceptionOutcome.COMPARISON_INVALID.value,
                    terminal_state=AgentRunTerminalState.NO_INCIDENT,
                    message=incomparable,
                )

        # 2. 执行已生效规则（只有 enabled 且适用于该指标的规则会被选中）
        rule_results = []
        matched_rules = []
        matched_samples: list[MetricSample] = []
        matched_reasons: list[str] = []
        sample_insufficient: list[str] = []

        for sample in samples:
            active = self.ruleset.active_for(sample.metric_id)
            if not active:
                continue
            for rule in active:
                insufficiency = self._check_sample_sufficiency(
                    sample, rule.preconditions.min_sample_size
                )
                if insufficiency:
                    sample_insufficient.append(insufficiency)
                    rule_results.append(
                        evaluate_rule(rule, sample)  # 内部会返回样本不足原因
                    )
                    continue
                result = evaluate_rule(rule, sample)
                rule_results.append(result)
                if result.matched:
                    matched_rules.append(rule)
                    matched_samples.append(sample)
                    matched_reasons.append(f"{rule.rule_id}: {result.reason}")

        if not rule_results:
            return StageOutcome(
                stage=self.name,
                status=PerceptionOutcome.NO_INCIDENT.value,
                terminal_state=AgentRunTerminalState.NO_INCIDENT,
                message="本轮没有适用于这些指标的已启用规则",
                extra={
                    "perception": PerceptionResult(
                        outcome=PerceptionOutcome.NO_INCIDENT,
                        rule_results=[],
                        message="无适用规则",
                    ).model_dump(mode="json")
                },
            )

        if not matched_rules:
            status = (
                PerceptionOutcome.INSUFFICIENT_SAMPLE
                if sample_insufficient and len(sample_insufficient) == len(rule_results)
                else PerceptionOutcome.NO_INCIDENT
            )
            return StageOutcome(
                stage=self.name,
                status=status.value,
                terminal_state=AgentRunTerminalState.NO_INCIDENT,
                message="；".join(r.reason for r in rule_results),
                extra={
                    "perception": PerceptionResult(
                        outcome=status,
                        rule_results=rule_results,
                        message="未命中已启用规则",
                    ).model_dump(mode="json")
                },
            )

        # 3. 建单（同一 run 内相同输入重跑不会重复建单：incident_id 由 run_id 决定，§2.8.2 幂等）
        incident = self._build_incident(
            ctx, matched_samples, [r.ref() for r in matched_rules], matched_reasons
        )
        ctx.incident = incident
        return StageOutcome(
            stage=self.name,
            status=PerceptionOutcome.INCIDENT.value,
            message=f"命中 {len(matched_rules)} 条规则，创建 Incident {incident.incident_id}",
            extra={
                "incident_ref": incident.incident_id,
                "rules_version": self.ruleset.rules_version,
                "rules_is_example": self.ruleset.is_example,
                "perception": PerceptionResult(
                    outcome=PerceptionOutcome.INCIDENT,
                    incident=incident,
                    rule_results=rule_results,
                    message=incident.summary,
                ).model_dump(mode="json"),
            },
        )


__all__ = ["PerceptionInput", "PerceptionStage"]
