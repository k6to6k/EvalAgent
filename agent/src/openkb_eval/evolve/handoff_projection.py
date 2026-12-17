"""把 ``metric.run`` 的结果投影成 v1.3 的 ``run_metric`` / ``case_result`` 行。

设计边界：

- **只搬事实，不补口径**。``caliber_json`` 由指标结果原样投影（指标、任务、题库、
  样本、置信区间、provenance），并额外写入 ``diagnostic_id``——``management.reports``
  用它识别诊断批、``shared_input`` 用它识别不可比批次。公式、IAA 一类的声明属于
  ``metric_definition``，本层不臆造。
- **缺字段就明确拒绝**。 ``run_metric`` 有 ``NOT NULL`` 与
  ``CHECK (status_light != 'na' OR na_reason IS NOT NULL)``；关键字段缺失时抛
  :class:`ProjectionGap`，由调用方记为「未投影原因」，而不是写一行看似合规的空记录。
- **状态灯口径显式**。上游若已给 ``green/yellow/red`` 直接沿用；诊断批只观测水位、
  不绑定目标线，落 ``trend`` 并在 ``light_reason`` 说明；``na``/``failed`` 必须自带原因。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from openkb_eval.evolve.metric_ids import to_code

#: 上游单位 → v1.3 ``run_metric.value_unit``。AUC 属比例尺度，落 ``ratio``，
#: 真实单位保留在 ``caliber_json.scopes[].unit``。
_VALUE_UNITS = {"ratio": "ratio", "auc": "ratio"}
_LIGHT_KEYS = {"green", "yellow", "red"}
_NA_STATUSES = {"na", "failed"}
_OBSERVED_STATUSES = {"measurable", "uncertain", "observation", "trend"}

_DIAGNOSTIC_LIGHT_REASON = "诊断批仅观测水位，未绑定目标线"


class ProjectionGap(ValueError):
    """结果缺少投影到 v1.3 必填字段；消息即未投影原因。"""


@dataclass(frozen=True)
class MetricProjection:
    """一行的 ``run_metric`` 取值，以及它绑定的题库。"""

    dataset_code: str
    dataset_version: str
    selected_count: int
    caliber_json: str
    values: dict[str, Any]


def _text(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and not isinstance(value, bool) else None


def _dataset_binding(payload: Mapping[str, Any]) -> tuple[str, str, int | None]:
    """返回 ``(dataset_code, version, selected_count)``。

    真实结果的规范形态是 ``datasets: [{dataset_id, version, selected_count}]``；
    周期性 Mock 夹具只给 ``dataset_version: "<code>@<version>"``，按同一语义解析。
    """
    items = payload.get("datasets")
    if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
        item = items[0]
        code, version = _text(item, "dataset_id"), _text(item, "version")
        if code is None or version is None:
            raise ProjectionGap("指标结果的题库分项缺少编号或版本")
        return code, version, _int(item.get("selected_count"))
    if items is not None:
        raise ProjectionGap("指标结果未绑定唯一的题库分项")
    raw = _text(payload, "dataset_version")
    code, _, version = (raw or "").partition("@")
    if not code or not version:
        raise ProjectionGap("指标结果缺少题库绑定（datasets 或 dataset_version）")
    return code, version, None


def _sample(payload: Mapping[str, Any]) -> tuple[int, int]:
    """返回 ``(valid_count, excluded_count)``。"""
    sample = payload.get("sample")
    if isinstance(sample, dict):
        valid = _int(sample.get("valid_count"))
        excluded = _int(sample.get("excluded_count")) or 0
        if valid is not None:
            return valid, excluded
    valid = _int(payload.get("sample_count"))
    if valid is not None:
        return valid, 0
    raise ProjectionGap("指标结果缺少有效样本量")


def _interval(payload: Mapping[str, Any]) -> tuple[float | None, float | None, float | None]:
    """返回 ``(lower, upper, level)``；无区间时三项为 None。"""
    interval = payload.get("confidence_interval")
    if interval is not None:
        if not isinstance(interval, dict):
            raise ProjectionGap("置信区间不是对象")
        lower, upper = _number(interval.get("lower")), _number(interval.get("upper"))
        level = _number(interval.get("level"))
    else:
        lower, upper = _number(payload.get("ci_lower")), _number(payload.get("ci_upper"))
        level = None
    if level is not None and not 0 <= level <= 1:
        raise ProjectionGap("置信水平超出 [0,1]")
    if lower is not None and upper is not None and lower > upper:
        raise ProjectionGap("置信区间上下界颠倒")
    return lower, upper, level


def _status_light(payload: Mapping[str, Any]) -> tuple[str, str | None, str | None]:
    """返回 ``(status_light, light_reason, na_reason)``。"""
    status = _text(payload, "provider_status") or _text(payload, "status")
    if status is None:
        raise ProjectionGap("指标结果缺少状态")
    lowered = status.lower()
    reason = _text(payload, "reason")
    if lowered in _LIGHT_KEYS:
        return lowered, reason, None
    if lowered in _NA_STATUSES:
        if reason is None:
            raise ProjectionGap(f"指标状态 {status} 缺少原因，无法满足 N/A 必填约束")
        return "na", None, reason
    if lowered in _OBSERVED_STATUSES:
        # 有值但未绑定目标线：按趋势观测落库，避免把「未判阈值」写成 N/A。
        return "trend", reason or _DIAGNOSTIC_LIGHT_REASON, None
    raise ProjectionGap(f"未知的指标状态：{status}")


def _caliber(payload: Mapping[str, Any], dataset_code: str) -> str:
    """口径声明 = 指标结果的真实分项；缺失的键不补造。"""
    provenance = payload.get("provenance")
    scope = {
        "metric_run_id": payload.get("metric_run_id"),
        "datasets": [dataset_code],
        "track": payload.get("track"),
        "unit": payload.get("unit"),
        "record_kind": payload.get("record_kind"),
        "status": payload.get("status"),
        "value": payload.get("value") if payload.get("value") is not None else payload.get("score"),
        "reason": payload.get("reason"),
        "sample": payload.get("sample"),
        "confidence_interval": payload.get("confidence_interval"),
        "provenance": provenance,
        "coverage": payload.get("coverage"),
        "qualification": payload.get("qualification"),
        "evidence_refs": payload.get("evidence_refs"),
        "scoring_evidence_refs": payload.get("scoring_evidence_refs"),
    }
    if isinstance(provenance, dict):
        if isinstance(provenance.get("question_source"), str):
            scope["question_source"] = provenance["question_source"]
        if isinstance(provenance.get("dataset_versions"), dict):
            # 让 shared_input 能核验分项版本与 run_dataset 一致。
            scope["provenance"] = {
                **provenance,
                "dataset_versions": {
                    **provenance["dataset_versions"], dataset_code: _version(payload),
                },
            }
    caliber = {
        "metric_code": to_code(_text(payload, "metric_id") or ""),
        "provider_metric_code": _text(payload, "metric_id"),
        "diagnostic_id": payload.get("diagnostic_id"),
        "task_id": payload.get("task_id"),
        "scopes": [scope],
    }
    return json.dumps(caliber, ensure_ascii=False, allow_nan=False, sort_keys=True)


def _version(payload: Mapping[str, Any]) -> str | None:
    raw = _text(payload, "dataset_version") or ""
    return raw.partition("@")[2] or None


def project_metric(payload: Mapping[str, Any]) -> MetricProjection:
    """把一条指标结果映射为 ``run_metric`` 取值；不可投影时抛 :class:`ProjectionGap`。"""
    if not isinstance(payload, Mapping):
        raise ProjectionGap("指标结果不是对象")
    metric_code = _text(payload, "metric_id")
    if metric_code is None:
        raise ProjectionGap("指标结果缺少 metric_id")
    dataset_code, dataset_version, selected = _dataset_binding(payload)
    unit = _text(payload, "unit") or "ratio"
    if unit not in _VALUE_UNITS:
        raise ProjectionGap(f"不支持的指标单位：{unit}")
    status_light, light_reason, na_reason = _status_light(payload)
    sample_size, excluded = _sample(payload)
    lower, upper, level = _interval(payload)
    # 真实结果经 ``_normalize`` 后点估计键为 ``score``；原始回包用 ``value``。
    value = _number(payload.get("value"))
    if value is None:
        value = _number(payload.get("score"))
    if status_light != "na" and value is None:
        raise ProjectionGap("已判定灯色的指标缺少点估计")
    if status_light in _LIGHT_KEYS and (lower is None or upper is None):
        raise ProjectionGap("已判定灯色的指标缺少置信区间")
    if selected is None:
        coverage = payload.get("coverage")
        selected = _int(coverage.get("selected_count")) if isinstance(coverage, dict) else None
    if selected is None:
        selected = sample_size
    provenance = payload.get("provenance")
    judge_calls = _int(provenance.get("judge_calls")) if isinstance(provenance, dict) else None

    return MetricProjection(
        dataset_code=dataset_code,
        dataset_version=dataset_version,
        selected_count=selected,
        caliber_json=_caliber(payload, dataset_code),
        values={
            "metric_code": to_code(metric_code),
            "value": value,
            "value_unit": _VALUE_UNITS[unit],
            "ci_lower": lower,
            "ci_upper": upper,
            "ci_level": level if level is not None else 0.95,
            "sample_size": sample_size,
            "failed_count": excluded,
            "target_value": _number(payload.get("target_value")),
            "status_light": status_light,
            "light_reason": light_reason,
            "na_reason": na_reason,
            "judge_calls": judge_calls if judge_calls is not None else 0,
        },
    )


#: M05 明细的 ``status`` 到 ``case_result.result`` 的显式映射。
_CASE_RESULTS = {
    "pass": "pass", "passed": "pass",
    "fail": "fail", "failed": "fail",
    "na": "na", "not_applicable": "na",
}


def case_result_rows(items: Any) -> list[dict[str, Any]]:
    """把 ``metrics/{code}/cases/list`` 的 items 映射为 ``case_result`` 行。

    未知状态直接报错：把「没看懂的状态」写成 pass/fail 会让逐题追溯失真。
    """
    if not isinstance(items, list):
        raise ProjectionGap("逐题明细不是数组")
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ProjectionGap("逐题明细含非对象条目")
        code = _text(item, "case_id") or _text(item, "id")
        if code is None:
            raise ProjectionGap("逐题明细缺少 case_id")
        raw = _text(item, "result") or _text(item, "status")
        result = _CASE_RESULTS.get((raw or "").lower())
        if result is None:
            raise ProjectionGap(f"逐题状态无法映射：{raw!r}")
        rows.append({
            "case_code": code,
            "result": result,
            "hit_count": _int(item.get("hit_count")),
            "gold_count": _int(item.get("gold_count")),
            "score": _number(item.get("value")),
            "fail_summary": _text(item, "summary"),
            "case_hash_snapshot": _text(item, "question_digest") or _text(item, "case_hash"),
        })
    return rows


__all__ = ["MetricProjection", "ProjectionGap", "case_result_rows", "project_metric"]
