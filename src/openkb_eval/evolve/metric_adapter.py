"""将模拟的 Metric 历史结果转换为感知阶段的内部输入。

Fixture 采用 v3.1 §8.3.1 的 waterlines / batch_results 逻辑字段，并透传 v3.2
可选计算时间与置信区间。真实 Metric 查询入口及 metric_version 来源尚未确认。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from math import isfinite
from typing import Any

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerType
from openkb_eval.evolve.rules import MetricSample
from openkb_eval.evolve.stages.perception import PerceptionInput


def _required_text(row: Mapping[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Metric Fixture 缺少有效字段 {key}", error_code="METRIC_FIXTURE_INVALID")
    return value


def _optional_timestamp(row: Mapping[str, Any], key: str) -> datetime | None:
    """仅解析来源中实际提供的带时区时间，缺失时保留为空。"""
    value = row.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"Metric Fixture 的 {key} 必须为带时区时间字符串",
                          error_code="METRIC_FIXTURE_INVALID")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConfigError(f"Metric Fixture 的 {key} 时间格式无效",
                          error_code="METRIC_FIXTURE_INVALID") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ConfigError(f"Metric Fixture 的 {key} 缺少时区",
                          error_code="METRIC_FIXTURE_INVALID")
    return parsed


def _optional_bound(row: Mapping[str, Any], key: str) -> float | None:
    """置信区间只接受上游给出的有限数，不根据指标值推算。"""
    value = row.get(key)
    if value is None:
        return None
    if type(value) not in (int, float) or not isfinite(value):
        raise ConfigError(f"Metric Fixture 的 {key} 不是有限数",
                          error_code="METRIC_FIXTURE_INVALID")
    return float(value)


def adapt_metric_fixture(
    fixture: Mapping[str, Any], *, target_id: str,
    trigger_type: TriggerType,
) -> PerceptionInput:
    """校验可信目标与 Metric Fixture 后关联批次，并透传显式触发类型。

    本函数只负责构造指标输入；若 Fixture 与触发类型同时无效，先抛 Fixture 的
    ``ConfigError``。触发类型的业务分类由成功构造输入后的 PerceptionStage 执行。
    """
    if not isinstance(fixture, Mapping):
        raise ConfigError("Metric Fixture 必须是对象", error_code="METRIC_FIXTURE_INVALID")
    if not isinstance(target_id, str) or not target_id.strip():
        raise ConfigError("target_id 必须来自有效任务上下文", error_code="METRIC_FIXTURE_INVALID")
    waterlines = fixture.get("waterlines")
    batches = fixture.get("batch_results")
    if not isinstance(waterlines, list) or not isinstance(batches, list):
        raise ConfigError("Fixture 需要 waterlines 与 batch_results 列表", error_code="METRIC_FIXTURE_INVALID")

    by_batch: dict[str, Mapping[str, Any]] = {}
    for batch in batches:
        if not isinstance(batch, Mapping):
            raise ConfigError("batch_result 必须是对象", error_code="METRIC_FIXTURE_INVALID")
        batch_id = _required_text(batch, "batch_id")
        if batch_id in by_batch:
            raise ConfigError(f"重复的 batch_id: {batch_id}", error_code="METRIC_FIXTURE_INVALID")
        status = _required_text(batch, "status")
        if status not in {"MEASURABLE", "N_A", "FAILED", "UNCERTAIN", "NOT_READY"}:
            raise ConfigError(f"未知的批次状态: {status}", error_code="METRIC_FIXTURE_INVALID")
        if status == "N_A" and (not isinstance(batch.get("n_a_reason"), str)
                                or not batch["n_a_reason"].strip()):
            raise ConfigError(f"N/A 批次 {batch_id} 缺少原因", error_code="METRIC_FIXTURE_INVALID")
        by_batch[batch_id] = batch

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in waterlines:
        if not isinstance(row, Mapping):
            raise ConfigError("waterline 必须是对象", error_code="METRIC_FIXTURE_INVALID")
        metric_id = _required_text(row, "metric_id")
        batch_id = _required_text(row, "batch_id")
        batch = by_batch.get(batch_id)
        if batch is None:
            raise ConfigError(f"找不到指标批次 {batch_id}", error_code="METRIC_FIXTURE_INVALID")
        # 补测属于诊断证据，不可静默加入正式趋势水位。
        if batch.get("derived_from"):
            raise ConfigError(f"补测批次 {batch_id} 不能作为正式水位", error_code="DIAGNOSTIC_NOT_BASELINE")
        if row.get("target_id") is not None and row["target_id"] != target_id:
            raise ConfigError(f"指标 {metric_id} 的 target_id 不匹配", error_code="TARGET_MISMATCH")
        period = _required_text(row, "period")
        dataset_version = _required_text(row, "dataset_version")
        count = row.get("sample_size")
        if type(count) is not int or count < 0:
            raise ConfigError(f"指标 {metric_id} 样本量无效", error_code="METRIC_FIXTURE_INVALID")
        status = batch["status"]
        reason = batch.get("n_a_reason") or batch.get("error_reason")
        if reason is not None and not isinstance(reason, str):
            raise ConfigError("批次状态原因必须是字符串", error_code="METRIC_FIXTURE_INVALID")
        value = row.get("value")
        if status == "MEASURABLE" and (type(value) not in (int, float)):
            raise ConfigError(f"指标 {metric_id} 缺少可计算数值", error_code="METRIC_FIXTURE_INVALID")
        if value is not None and type(value) not in (int, float):
            raise ConfigError(f"指标 {metric_id} 数值类型无效", error_code="METRIC_FIXTURE_INVALID")
        refs = row.get("evidence_refs", [])
        if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
            raise ConfigError("evidence_refs 必须是字符串列表", error_code="METRIC_FIXTURE_INVALID")
        version = row.get("metric_version")
        if version is not None and (not isinstance(version, str) or not version.strip()):
            raise ConfigError("metric_version 类型无效", error_code="METRIC_FIXTURE_INVALID")
        computed_at = _optional_timestamp(row, "computed_at")
        ci_lower = _optional_bound(row, "ci_lower")
        ci_upper = _optional_bound(row, "ci_upper")
        if ci_lower is not None and ci_upper is not None and ci_lower > ci_upper:
            raise ConfigError("Metric Fixture 的置信区间下界大于上界",
                              error_code="METRIC_FIXTURE_INVALID")
        grouped.setdefault(metric_id, []).append({
            "period": period, "dataset_version": dataset_version,
            "metric_version": version, "batch_id": batch_id,
            "computed_at": computed_at, "ci_lower": ci_lower, "ci_upper": ci_upper,
            "value": value, "sample_size": count, "status": status,
            "status_reason": reason,
            "evidence_refs": refs,
        })

    samples: list[MetricSample] = []
    for metric_id, points in grouped.items():
        sample = MetricSample(
            metric_id=metric_id, dataset_version=points[0]["dataset_version"],
            periods=tuple(p["period"] for p in points),
            values=tuple(p["value"] for p in points),
            sample_sizes=tuple(p["sample_size"] for p in points),
            target_id=target_id, metric_version=points[0]["metric_version"],
            point_dataset_versions=tuple(p["dataset_version"] for p in points),
            point_metric_versions=tuple(p["metric_version"] for p in points),
            result_statuses=tuple(p["status"] for p in points),
            status_reasons=tuple(p["status_reason"] for p in points),
            batch_ids=tuple(p["batch_id"] for p in points),
            point_computed_ats=tuple(p["computed_at"] for p in points),
            point_ci_lowers=tuple(p["ci_lower"] for p in points),
            point_ci_uppers=tuple(p["ci_upper"] for p in points),
            evidence_refs=tuple(dict.fromkeys(ref for p in points for ref in p["evidence_refs"])),
        )
        sample.validate()
        samples.append(sample)
    return PerceptionInput(target_id=target_id, metric_samples=tuple(samples),
                           trigger_type=trigger_type, is_mock=True)


__all__ = ["adapt_metric_fixture"]
