"""指标注册口径与目标线的 v1.3 落库。

两个来源，互不混淆：

- ``metric_definition``：**指标怎么算**。来自 ``config/metric_definitions.json``（人工维护，
  逐条注明 REQUIREMENTS 章节）；触发级别与 backend 以 ``metric_registry.json`` 为准，
  本模块只合并不改判。
- ``metric_target``：**目标是哪条线**。来自运行所用规则集（``below`` / ``above`` 阈值即
  该规则对指标的绝对目标线），按被测系统登记，``effective_from`` 取本批次启动时刻。

缺字段就跳过并返回原因，不补造公式或目标值——口径与目标线都不能由程序猜。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from openkb_eval.evolve.rules import DegradationRule, RuleSet, ThresholdType


@dataclass(frozen=True)
class DefinitionGap:
    """一条口径无法落库的原因。"""

    metric_code: str
    reason: str


def load_metric_definitions(path: str | Path) -> dict[str, dict[str, Any]]:
    """读取指标口径文件；结构非法即报错，不做宽容解析。"""
    source = Path(path)
    raw = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("指标口径文件必须是对象")
    items = raw.get("metrics")
    if not isinstance(items, list):
        raise ValueError("指标口径文件的 metrics 必须是数组")
    result: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"指标口径第 {index} 项必须是对象")
        code = item.get("metric_code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"指标口径第 {index} 项缺少 metric_code")
        if code in result:
            raise ValueError(f"指标口径重复：{code}")
        result[code] = item
    return result


def definition_row(
    definition: Mapping[str, Any], capability: Any | None,
) -> tuple[str, tuple[Any, ...]] | DefinitionGap:
    """把一条口径与注册表能力合并成 ``metric_definition`` 行。"""
    code = str(definition["metric_code"])
    required = ("name", "layer", "dimension", "formula", "formula_source", "depends_probes")
    missing = [key for key in required if not definition.get(key)]
    if missing:
        return DefinitionGap(code, f"口径缺少 {', '.join(missing)}")
    if capability is None:
        return DefinitionGap(code, "指标注册表未收录，无法确定触发级别与 backend")
    layer, dimension = definition["layer"], definition["dimension"]
    if layer not in {"M1", "M2", "M3"}:
        return DefinitionGap(code, f"layer 非法：{layer}")
    if dimension not in {"quality", "security", "asset", "business"}:
        return DefinitionGap(code, f"dimension 非法：{dimension}")
    probes = definition["depends_probes"]
    if not isinstance(probes, (list, tuple)) or not all(isinstance(x, str) for x in probes):
        return DefinitionGap(code, "depends_probes 必须是字符串数组")
    min_sample = definition.get("min_sample_size", 200)
    if type(min_sample) is not int or min_sample < 0:
        return DefinitionGap(code, "min_sample_size 必须是非负整数")
    order = definition.get("display_order", 0)
    if type(order) is not int:
        return DefinitionGap(code, "display_order 必须是整数")
    return code, (
        definition["name"], layer, dimension, definition["formula"],
        definition["formula_source"], json.dumps(list(probes), ensure_ascii=False),
        capability.backend_type,
        json.dumps(sorted(capability.trigger_levels), ensure_ascii=False),
        min_sample, int(bool(definition.get("is_trend_only", False))),
        definition.get("ci_method"), order, 1,
    )


def target_rows(ruleset: RuleSet) -> list[dict[str, Any]]:
    """把规则集中「低于/高于固定阈值」翻译成绝对目标线。

    只有 ``below`` / ``above`` 是绝对目标；``down_by_pp`` 之类是相对劣化规则，
    不产出目标线（其阈值不能被解释为「目标值」）。
    """
    rows: dict[str, dict[str, Any]] = {}
    for rule in ruleset.rules:
        if not rule.enabled:
            continue
        for metric_id in rule.applies_to.metric_ids:
            row = _target_from_rule(metric_id, rule)
            if row is None:
                continue
            existing = rows.get(metric_id)
            # 同一指标多规则时，保留最严格的阈值但如实记录来源规则。
            if existing is None or _stricter(row, existing):
                rows[metric_id] = row
    return list(rows.values())


def _target_from_rule(metric_id: str, rule: DegradationRule) -> dict[str, Any] | None:
    if rule.threshold_type is ThresholdType.BELOW:
        relation = "gte"
    elif rule.threshold_type is ThresholdType.ABOVE:
        relation = "lte"
    else:
        return None
    return {
        "metric_code": metric_id,
        "target_value": float(rule.threshold_value),
        "target_relation": relation,
        "tolerance_pp": 0.0,
        "baseline_note": f"{rule.ref()}：{rule.source}" if rule.source else rule.ref(),
    }


def _stricter(candidate: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    if candidate["target_relation"] != current["target_relation"]:
        # 方向冲突时不自动取舍，保留先出现者，由人工核对规则。
        return False
    if candidate["target_relation"] == "gte":
        return candidate["target_value"] > current["target_value"]
    return candidate["target_value"] < current["target_value"]


__all__ = [
    "DefinitionGap",
    "definition_row",
    "load_metric_definitions",
    "target_rows",
]
