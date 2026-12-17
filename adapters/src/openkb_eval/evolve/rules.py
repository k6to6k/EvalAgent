"""劣化规则：外置配置 + 示例规则，代码中不含任何阈值。

依据：
- v3.0 §2.4.1：劣化规则须「可版本化配置管理」；规则至少声明
  ``rule_id / rule_version / applies_to / window / threshold / preconditions / action / enabled``；
  并明确三条约束：
    1. 只执行符合 Schema、已生效且适用于当前指标的规则；
    2. **配置中的示例阈值不自动视为正式触发条件**；
    3. 配置缺失、配置无效或求值异常时明确记录错误，**不得静默视为未命中**。
- 用户本轮要求：「劣化版本有示例规则即可，后续会扩展到可配置调整，而不是在代码里写死」。

因此：规则值全部来自 YAML 配置文件（``config/rules/example_rules.yaml``），
本模块只负责**加载、校验、求值**，不含任何业务阈值常量。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

import yaml

from openkb_eval.core.errors import ConfigError
from openkb_eval.core.models import RuleResult


class ThresholdType(str, Enum):
    """阈值类型。新增类型时只需扩展 ``_check_threshold``，不需要改五阶段流程。"""

    #: 观察窗口内累计下降至少 N 个百分点（如 3 周内从 0.86 降到 0.78，下降 8pp）
    DOWN_BY_PP = "down_by_pp"
    #: 最新值低于绝对阈值
    BELOW = "below"
    #: 最新值高于绝对阈值（越小越好的指标，如幻觉率）
    ABOVE = "above"
    #: 环比连续 N 期下降
    CONSECUTIVE_DOWN = "consecutive_down"


class RuleAction(str, Enum):
    """命中后的动作（v3.0 §2.4.1 ``action``）。框架期只实现建单与记录。"""

    CREATE_INCIDENT = "create_incident"
    RECORD_ONLY = "record_only"


@dataclass(frozen=True)
class AppliesTo:
    metric_ids: tuple[str, ...]
    scenarios: tuple[str, ...] = ()


@dataclass(frozen=True)
class Preconditions:
    min_sample_size: int = 0
    same_dataset_version: bool = True


@dataclass(frozen=True)
class DegradationRule:
    """一条劣化规则。字段与 v3.0 §2.4.1 声明项一一对应。"""

    rule_id: str
    rule_version: str
    applies_to: AppliesTo
    window_periods: int
    threshold_type: ThresholdType
    threshold_value: float
    preconditions: Preconditions
    action: RuleAction
    enabled: bool
    source: str = ""

    def ref(self) -> str:
        """返回 ``规则ID@版本``，写入 ``Incident.rule_refs``（§2.4.1 要求保存规则版本）。"""
        return f"{self.rule_id}@{self.rule_version}"


@dataclass(frozen=True)
class RuleSet:
    """一份已加载的规则集。``is_example`` 必须随运行记录一起披露。"""

    rules_version: str
    is_example: bool
    rules: tuple[DegradationRule, ...] = field(default_factory=tuple)

    def active_for(self, metric_id: str) -> list[DegradationRule]:
        return [
            rule for rule in self.rules if rule.enabled and metric_id in rule.applies_to.metric_ids
        ]


# ---------------------------------------------------------------------------
# 加载
# ---------------------------------------------------------------------------

_SUPPORTED_TOP_KEYS = {"rules_version", "is_example", "rules"}
_SUPPORTED_RULE_KEYS = {
    "rule_id",
    "rule_version",
    "applies_to",
    "window",
    "threshold",
    "preconditions",
    "action",
    "enabled",
    "source",
}


def _require(mapping: dict[str, Any], key: str, where: str) -> Any:
    if key not in mapping:
        raise ConfigError(f"规则配置缺少必填项 {key}（{where}）", error_code="RULE_CONFIG_INVALID")
    return mapping[key]


def load_ruleset(path: str | Path) -> RuleSet:
    """从 YAML 加载规则集。

    任何配置问题都必须抛 ``ConfigError``，由感知阶段转成 ``RULE_CONFIG_ERROR`` ——
    绝不静默退化成「未命中」（v3.0 §2.4.1 第 3 条）。
    """
    rule_path = Path(path)
    if not rule_path.is_file():
        raise ConfigError(f"规则配置文件不存在: {rule_path}", error_code="RULE_CONFIG_MISSING")

    try:
        raw = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # YAML 语法错误必须显式报出
        raise ConfigError(
            f"规则配置文件不是合法 YAML: {exc}", error_code="RULE_CONFIG_INVALID"
        ) from exc

    if not isinstance(raw, dict):
        raise ConfigError("规则配置根节点必须是对象", error_code="RULE_CONFIG_INVALID")

    unknown_top = set(raw) - _SUPPORTED_TOP_KEYS
    if unknown_top:
        raise ConfigError(
            f"规则配置含未知顶层字段: {sorted(unknown_top)}", error_code="RULE_CONFIG_INVALID"
        )

    rules: list[DegradationRule] = []
    for index, item in enumerate(_require(raw, "rules", "root")):
        where = f"rules[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where} 必须是对象", error_code="RULE_CONFIG_INVALID")
        unknown = set(item) - _SUPPORTED_RULE_KEYS
        if unknown:
            raise ConfigError(
                f"{where} 含未知字段: {sorted(unknown)}", error_code="RULE_CONFIG_INVALID"
            )

        applies = _require(item, "applies_to", where)
        threshold = _require(item, "threshold", where)
        preconditions = item.get("preconditions", {})
        window = _require(item, "window", where)

        try:
            rules.append(
                DegradationRule(
                    rule_id=str(_require(item, "rule_id", where)),
                    rule_version=str(_require(item, "rule_version", where)),
                    applies_to=AppliesTo(
                        metric_ids=tuple(str(m) for m in _require(applies, "metric_ids", where)),
                        scenarios=tuple(str(s) for s in applies.get("scenarios", [])),
                    ),
                    window_periods=int(_require(window, "periods", where)),
                    threshold_type=ThresholdType(str(_require(threshold, "type", where))),
                    threshold_value=float(_require(threshold, "value", where)),
                    preconditions=Preconditions(
                        min_sample_size=int(preconditions.get("min_sample_size", 0)),
                        same_dataset_version=bool(preconditions.get("same_dataset_version", True)),
                    ),
                    action=RuleAction(str(item.get("action", RuleAction.CREATE_INCIDENT.value))),
                    enabled=bool(_require(item, "enabled", where)),
                    source=str(item.get("source", "")),
                )
            )
        except ValueError as exc:  # 枚举值非法
            raise ConfigError(f"{where} 取值非法: {exc}", error_code="RULE_CONFIG_INVALID") from exc

    rules_version = str(_require(raw, "rules_version", "root"))
    is_example = bool(raw.get("is_example", False))

    duplicated = {r.rule_id for r in rules if [x.rule_id for x in rules].count(r.rule_id) > 1}
    if duplicated:
        raise ConfigError(f"规则 ID 重复: {sorted(duplicated)}", error_code="RULE_CONFIG_INVALID")

    return RuleSet(rules_version=rules_version, is_example=is_example, rules=tuple(rules))


class RuleRepository(Protocol):
    """规则来源协议。后续接策略库（v3.0 §3.2.1「策略配置」）时实现本协议即可。"""

    def load_active(self) -> RuleSet: ...


class FileRuleRepository:
    """从文件加载规则集的默认实现。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load_active(self) -> RuleSet:
        return load_ruleset(self.path)


# ---------------------------------------------------------------------------
# 求值
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSample:
    """一条待判定的指标序列（来自 Metric 读数，框架期为 Mock 数据）。

    ``values`` 按时间正序，长度应覆盖规则的 ``window_periods``。
    """

    metric_id: str
    dataset_version: str
    periods: tuple[str, ...]
    values: tuple[float, ...]
    sample_sizes: tuple[int, ...]

    def validate(self) -> None:
        if not (len(self.periods) == len(self.values) == len(self.sample_sizes)):
            raise ConfigError(
                f"指标 {self.metric_id} 的序列长度不一致",
                error_code="METRIC_SERIES_INVALID",
            )
        if not self.values:
            raise ConfigError(f"指标 {self.metric_id} 序列为空", error_code="METRIC_SERIES_INVALID")


def _check_threshold(rule: DegradationRule, values: tuple[float, ...]) -> tuple[bool, str]:
    """按阈值类型判定。返回 (是否命中, 原因)。"""
    window = rule.window_periods
    if len(values) < window:
        return False, f"有效期数 {len(values)} 小于窗口 {window}，不判定趋势"

    window_values = values[-window:]
    latest = window_values[-1]

    if rule.threshold_type is ThresholdType.DOWN_BY_PP:
        # 百分点在 0–1 尺度下需换算：1pp = 0.01
        drop_pp = (window_values[0] - latest) * 100
        if drop_pp >= rule.threshold_value:
            return True, (
                f"{window} 期内累计下降 {drop_pp:.2f}pp，达到阈值 {rule.threshold_value}pp"
            )
        return False, f"{window} 期内累计下降 {drop_pp:.2f}pp，未达阈值 {rule.threshold_value}pp"

    if rule.threshold_type is ThresholdType.BELOW:
        if latest < rule.threshold_value:
            return True, f"最新值 {latest:.4f} 低于阈值 {rule.threshold_value}"
        return False, f"最新值 {latest:.4f} 未低于阈值 {rule.threshold_value}"

    if rule.threshold_type is ThresholdType.ABOVE:
        if latest > rule.threshold_value:
            return True, f"最新值 {latest:.4f} 高于阈值 {rule.threshold_value}"
        return False, f"最新值 {latest:.4f} 未高于阈值 {rule.threshold_value}"

    if rule.threshold_type is ThresholdType.CONSECUTIVE_DOWN:
        need = int(rule.threshold_value)
        tail = values[-(need + 1) :]
        if len(tail) < need + 1:
            return False, f"期数不足以判定连续 {need} 期下降"
        down = all(tail[i] > tail[i + 1] for i in range(len(tail) - 1))
        if down:
            return True, f"连续 {need} 期下降"
        return False, f"未连续 {need} 期下降"

    return False, f"未知阈值类型 {rule.threshold_type}"  # pragma: no cover


def evaluate_rule(rule: DegradationRule, sample: MetricSample) -> RuleResult:
    """对单条规则求值，前置条件不满足时如实记录原因，不判定为劣化。"""
    pre = rule.preconditions

    if pre.min_sample_size and min(sample.sample_sizes) < pre.min_sample_size:
        return RuleResult(
            rule_id=rule.rule_id,
            rule_version=rule.rule_version,
            matched=False,
            reason=(
                f"样本不足：最小样本量 {min(sample.sample_sizes)} < 要求 {pre.min_sample_size}，"
                "不判定趋势劣化"
            ),
        )

    matched, reason = _check_threshold(rule, sample.values)
    return RuleResult(
        rule_id=rule.rule_id,
        rule_version=rule.rule_version,
        matched=matched,
        reason=reason,
    )


__all__ = [
    "AppliesTo",
    "DegradationRule",
    "FileRuleRepository",
    "MetricSample",
    "Preconditions",
    "RuleAction",
    "RuleRepository",
    "RuleSet",
    "ThresholdType",
    "evaluate_rule",
    "load_ruleset",
]
