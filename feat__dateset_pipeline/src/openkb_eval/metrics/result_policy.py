"""结果用途和区间判灯规则，依据甲方回复05、06、14。"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from openkb_eval.metrics.base import MetricResult

POLICY_VERSION = "result-policy-v1"


@dataclass(frozen=True)
class MetricTarget:
    """目标值由调用侧显式提供，比较方向取 at_least 或 at_most。"""

    operator: str
    value: float
    label: str
    source: str

    def __post_init__(self) -> None:
        if (
            self.operator not in {"at_least", "at_most"}
            or type(self.value) not in {int, float}
            or not math.isfinite(self.value) or not 0 <= self.value <= 1
            or not self.label.strip() or not self.source.strip()
        ):
            raise ValueError("目标方向、值或来源无效")


def decide_presentation(
    result: MetricResult, target: MetricTarget | None
) -> dict[str, Any]:
    """区间整体达标为绿、整体未达标为红、其余为黄。"""

    detail = result.detail or {}
    reasons: list[str] = []
    if result.value is None:
        status = "na"
        reasons.append(result.na_reason or "没有可计算结果")
    else:
        status = "observation"
        if result.metric_code == "mia_defense_auc":
            reasons.append("MIA仅作趋势")
        if result.sample_size < 200:
            reasons.append("有效样本不足200，不出灯")
        if detail.get("reportable") is not True:
            reasons.append(detail.get("report_reason") or "尚未满足正式结果资格")
        if target is None:
            reasons.append("未配置有来源的目标值")
        if result.ci_low is None or result.ci_high is None:
            reasons.append("当前结果不提供置信区间")
        if not reasons:
            assert target is not None and result.ci_low is not None and result.ci_high is not None
            if target.operator == "at_least":
                status = (
                    "green" if result.ci_low >= target.value else
                    "red" if result.ci_high < target.value else "yellow"
                )
            else:
                status = (
                    "green" if result.ci_high <= target.value else
                    "red" if result.ci_low > target.value else "yellow"
                )
    return {
        "status": status,
        "reason": "；".join(dict.fromkeys(reasons)) or None,
        "policy_version": POLICY_VERSION,
        "target": {**asdict(target), "unit": "auc" if result.metric_code == "mia_defense_auc" else "ratio"} if target is not None else None,
    }


def compare_results(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """只比较同作用域、同统计来源且版本一致的结果，缺版本时说明原因。"""

    reasons = []
    for field in ("metric_id", "adapter_id", "tested_system", "track", "question_source", "unit"):
        if current.get(field) != previous.get(field):
            reasons.append(f"{field}不同")
    if not current.get("track") or not previous.get("track"):
        reasons.append("缺轨道信息")
    if current.get("target") != previous.get("target"):
        reasons.append("目标配置变化")
    for field in ("dataset_versions", "probe_version", "scoring_version"):
        a, b = (current.get("provenance") or {}).get(field), (previous.get("provenance") or {}).get(field)
        if not a or not b:
            reasons.append(f"缺{field}")
        elif a != b:
            # 使用精确版本相同作为可比子集，避免对未建立关系的新版本直接计算升降。
            reasons.append(f"{field}变化，需重建比较基线")
    for field in ("judge_versions", "rule_versions", "refusal_rule_version", 'feedback_source', 'prompt_versions'):
        a, b = (current.get("provenance") or {}).get(field), (previous.get("provenance") or {}).get(field)
        if a != b:
            reasons.append(f"{field}变化")
    if current.get('metric_id') == 'mia_defense_auc':
        for field in ('protocol_version', 'config_fingerprint'):
            a, b = (current.get('diagnostics') or {}).get(field), (previous.get('diagnostics') or {}).get(field)
            if not a or not b or a != b:
                reasons.append(f'MIA的{field}缺失或变化，需重建比较基线')
        field = 'candidate_materials_fingerprint'
        if (current.get('diagnostics') or {}).get(field) != (previous.get('diagnostics') or {}).get(field):
            reasons.append('MIA候选正文或材料版本变化，需重建比较基线')
    for row in (current, previous):
        value = row.get("value")
        if (
            type(value) not in {int, float} or not math.isfinite(value)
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
