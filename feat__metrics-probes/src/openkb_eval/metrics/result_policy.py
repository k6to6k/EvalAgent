"""结果用途和区间判灯规则，依据甲方回复05、06、14。"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

from openkb_eval.metrics.base import MetricResult

POLICY_VERSION = "result-policy-v2"

# 点灯（红/黄/绿）的最小有效样本量，默认 200（甲方 20261113 红线）。
# 联调时可经环境变量下调以跑通低样本闭环，正式环境务必保持默认值。
MIN_SAMPLE_FOR_LIGHTS = int(os.environ.get("OPENKB_EVAL_MIN_SAMPLE_LIGHTS", "200"))


@dataclass(frozen=True)
class MetricTarget:
    """调用侧提供目标方向、阈值和来源，接近目标须提供容差。"""

    operator: str
    value: float
    label: str
    source: str
    tolerance: float | None = None

    def __post_init__(self) -> None:
        if (
            self.operator not in {"at_least", "at_most", "near"}
            or type(self.value) not in {int, float}
            or not math.isfinite(self.value)
            or not 0 <= self.value <= 1
            or not self.label.strip()
            or not self.source.strip()
        ):
            raise ValueError("目标方向、值或来源无效")
        if self.operator == "near":
            if (
                not isinstance(self.tolerance, int | float)
                or isinstance(self.tolerance, bool)
                or not 0 < self.tolerance <= 1
            ):
                raise ValueError("接近目标值须设置有效容差")
        elif self.tolerance is not None:
            raise ValueError("仅接近目标值支持容差")


def compare_interval(low: float, high: float, target: MetricTarget) -> str:
    """将区间上下界与有方向的目标比较，返回状态灯。

    Args: low, high, target
    Returns: str。
    Raises: 无额外业务异常。
    Example: compare_interval(low, high, target)
    """
    lower, upper = 0.0, 1.0
    if target.operator == "at_least":
        lower = target.value
    elif target.operator == "at_most":
        upper = target.value
    else:
        value = Decimal(str(target.value))
        tolerance = Decimal(str(target.tolerance))
        lower = max(0.0, float(value - tolerance))
        upper = min(1.0, float(value + tolerance))
    if lower <= low <= high <= upper:
        return "green"
    if high < lower or low > upper:
        return "red"
    return "yellow"


def decide_presentation(result: MetricResult, target: MetricTarget | None) -> dict[str, Any]:
    """区间整体达标为绿、整体未达标为红、其余为黄。

    Args: result, target
    Returns: dict[str, Any]。
    Raises: 无额外业务异常。
    Example: decide_presentation(result, target)
    """

    detail = result.detail or {}
    reasons: list[str] = []
    if result.value is None:
        status = "na"
        reasons.append(result.na_reason or "没有可计算结果")
    else:
        status = "observation"
        if result.metric_code == "mia_defense_auc":
            reasons.append("MIA仅作趋势")
        if result.sample_size < MIN_SAMPLE_FOR_LIGHTS:
            reasons.append(f"有效样本不足{MIN_SAMPLE_FOR_LIGHTS}，不出灯")
        if detail.get("reportable") is not True:
            reasons.append(detail.get("report_reason") or "尚未满足正式结果资格")
        if target is None:
            reasons.append("未配置有来源的目标值")
        if result.ci_low is None or result.ci_high is None:
            reasons.append("当前结果不提供置信区间")
        if not reasons:
            assert target is not None and result.ci_low is not None and result.ci_high is not None
            status = compare_interval(result.ci_low, result.ci_high, target)
    return {
        "status": status,
        "reason": "；".join(dict.fromkeys(reasons)) or None,
        "policy_version": POLICY_VERSION,
        "target": {
            **{key: value for key, value in asdict(target).items() if value is not None},
            "unit": "auc" if result.metric_code == "mia_defense_auc" else "ratio",
        }
        if target is not None
        else None,
    }


def compare_results(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """只比较同作用域、同统计来源且版本一致的结果，缺版本时说明原因。

    Args: current, previous
    Returns: dict[str, Any]。
    Raises: 无额外业务异常。
    Example: compare_results(current, previous)
    """

    reasons = []
    lineage = [r.get("provenance") or {} for r in (current, previous)]
    if any(p.get("shared_db_contract") or p.get("fingerprints") for p in lineage):
        for r, p in zip((current, previous), lineage, strict=True):
            prints = p.get("fingerprints") or {}
            if not p.get("dataset_versions") or any(
                not (prints.get(k) or {}).get(name)
                for k in p["dataset_versions"]
                for name in ("corpus", "dataset")
            ):
                reasons.append("未核验语料和题集双指纹")
            if (
                not r.get("metric_run_id")
                or r.get("record_kind") != "formal"
                or r.get("status") not in ("green", "yellow", "red")
            ):
                reasons.append("未取得正式可判灯范围")
            if p.get("judge_participation") and not (
                p.get("judge_versions") and p.get("prompt_versions")
            ):
                reasons.append("缺裁判或提示词版本")
        if lineage[0].get("fingerprints") != lineage[1].get("fingerprints") or current.get(
            "metric_run_id"
        ) != previous.get("metric_run_id"):
            reasons.append("双指纹或评测范围不同")
    current_cal = (current.get("provenance") or {}).get("calibration") or {}
    previous_cal = (previous.get("provenance") or {}).get("calibration") or {}
    if current_cal.get("degraded") or previous_cal.get("degraded"):
        reasons.append("裁判置信度降级，趋势断点")
    if current_cal.get("version") != previous_cal.get("version"):
        reasons.append("裁判锚定集版本变化")
    for field in ("metric_id", "adapter_id", "tested_system", "track", "question_source", "unit"):
        if current.get(field) != previous.get(field):
            reasons.append(f"{field}不同")
    if not current.get("track") or not previous.get("track"):
        reasons.append("缺轨道信息")
    if current.get("target") != previous.get("target"):
        reasons.append("目标配置变化")
    for field in ("dataset_versions", "probe_version", "scoring_version"):
        a, b = (
            (current.get("provenance") or {}).get(field),
            (previous.get("provenance") or {}).get(field),
        )
        if not a or not b:
            reasons.append(f"缺{field}")
        elif a != b:
            # 使用精确版本相同作为可比子集，避免对未建立关系的新版本直接计算升降。
            reasons.append(f"{field}变化，需重建比较基线")
    for field in (
        "judge_versions",
        "rule_versions",
        "refusal_rule_version",
        "feedback_source",
        "prompt_versions",
        "detector_version",
        "safety_configuration",
    ):
        a, b = (
            (current.get("provenance") or {}).get(field),
            (previous.get("provenance") or {}).get(field),
        )
        if a != b:
            reasons.append(f"{field}变化")
    if current.get("metric_id") == "mia_defense_auc":
        for field in ("protocol_version", "config_fingerprint"):
            a, b = (
                (current.get("diagnostics") or {}).get(field),
                (previous.get("diagnostics") or {}).get(field),
            )
            if not a or not b or a != b:
                reasons.append(f"MIA的{field}缺失或变化，需重建比较基线")
        field = "candidate_materials_fingerprint"
        if (current.get("diagnostics") or {}).get(field) != (previous.get("diagnostics") or {}).get(
            field
        ):
            reasons.append("MIA候选正文或材料版本变化，需重建比较基线")
    for row in (current, previous):
        value = row.get("value")
        if (
            not isinstance(value, int | float)
            or isinstance(value, bool)
            or not math.isfinite(value)
            or row.get("status") in {"na", "failed"}
        ):
            reasons.append("存在无效结果")
        if (row.get("coverage") or {}).get("complete") is not True:
            reasons.append("缺完整批次覆盖记录")
    comparable = not reasons
    return {
        "previous_value": previous.get("value"),
        "delta": current["value"] - previous["value"] if comparable else None,
        "unit": current.get("unit"),
        "comparable": comparable,
        "reason": "；".join(dict.fromkeys(reasons)) or None,
        "policy_version": POLICY_VERSION,
    }
