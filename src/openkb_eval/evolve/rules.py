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
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, Protocol

import yaml

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import RuleResult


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
    #: 按自然周逐周连续下降，并累计下降至少 N 个百分点
    WEEKLY_DOWN_BY_PP = "weekly_down_by_pp"
    #: 单期最新值低于该指标在批次启动时实际生效的目标线（不把目标值写死在规则里）
    BELOW_TARGET = "below_target"
    #: 单期最新值高于该指标在批次启动时实际生效的目标线（越小越好的指标）
    ABOVE_TARGET = "above_target"


class RuleAction(str, Enum):
    """当前 metric_drop 规则仅支持建单；其他动作需明确交接契约后接入。"""

    CREATE_INCIDENT = "create_incident"


@dataclass(frozen=True)
class AppliesTo:
    metric_ids: tuple[str, ...]
    scenarios: tuple[str, ...] = ()


@dataclass(frozen=True)
class Preconditions:
    min_sample_size: int = 0
    same_dataset_version: bool = True
    #: 单期目标规则可选要求：记录必须是正式（record_kind=formal）结果。
    require_formal: bool = False
    #: 规则可选要求：上游 qualification.reportable 必须显式为 true（不把缺失当作可信）。
    require_reportable: bool = False
    #: 目标线阈值可选要求：置信区间也要整体越过目标线，不能只凭点估计出单。
    require_ci_confirmation: bool = False
    #: 可选要求：当前 RUN 最新测点必须至少有 1 条当前 RUN 内有效证据引用。
    require_evidence: bool = False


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

    def minimum_sample(self, counts: tuple[int | None, ...]) -> int:
        """样本门槛：周趋势只看触发窗口内的观测点，窗口之前的小样本不参与判定。"""
        usable = [count for count in counts if count is not None]
        if not usable:
            return 0
        if self.threshold_type is ThresholdType.WEEKLY_DOWN_BY_PP:
            return min(usable[-self.window_periods:])
        return min(usable)


@dataclass(frozen=True)
class RuleSet:
    """一份已加载的规则集。``is_example`` 必须随运行记录一起披露。"""

    rules_version: str
    is_example: bool
    rules: tuple[DegradationRule, ...] = field(default_factory=tuple)
    review_pending: bool = False
    file_sha256: str | None = field(default=None, compare=False)

    def active_for(self, metric_id: str) -> list[DegradationRule]:
        """只选启用且指向该指标的规则；场景/生效期依赖后续配置契约。"""
        return [
            rule for rule in self.rules if rule.enabled and metric_id in rule.applies_to.metric_ids
        ]


# ---------------------------------------------------------------------------
# 加载
# ---------------------------------------------------------------------------

_SUPPORTED_TOP_KEYS = {"rules_version", "is_example", "rules", "review_pending"}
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


def _as_bool(value: Any, where: str) -> bool:
    """配置布尔值不接受字符串，否则 bool('false') 会被误判为 True。"""
    if type(value) is not bool:
        raise ConfigError(f"{where} 必须为布尔值", error_code="RULE_CONFIG_INVALID")
    return value


def _validate_rule(rule: DegradationRule) -> None:
    """加载和直接构造规则时使用相同约束，防止无效规则进入求值。"""
    if (not isinstance(rule.rule_id, str) or not rule.rule_id.strip()
        or not isinstance(rule.rule_version, str) or not rule.rule_version.strip()
        or not rule.applies_to.metric_ids):
        raise ConfigError("规则标识、版本和适用指标不能为空", error_code="RULE_CONFIG_INVALID")
    if rule.window_periods < 1 or rule.preconditions.min_sample_size < 0:
        raise ConfigError("规则窗口和样本门槛无效", error_code="RULE_CONFIG_INVALID")
    target_types = (ThresholdType.BELOW_TARGET, ThresholdType.ABOVE_TARGET)
    if type(rule.threshold_value) not in (int, float) or not isfinite(rule.threshold_value):
        raise ConfigError("规则阈值必须为有限数", error_code="RULE_CONFIG_INVALID")
    if rule.threshold_type in target_types and rule.window_periods != 1:
        raise ConfigError("单期目标线规则只能使用 window.periods=1", error_code="RULE_CONFIG_INVALID")
    if rule.threshold_type is ThresholdType.WEEKLY_DOWN_BY_PP and (
        rule.window_periods < 2 or not 0 <= rule.threshold_value <= 100
    ):
        raise ConfigError("周降幅需要至少两个观测点，累计降幅应为 0 至 100pp", error_code="RULE_CONFIG_INVALID")
    if rule.threshold_type is ThresholdType.CONSECUTIVE_DOWN and (
        rule.threshold_value < 1 or not float(rule.threshold_value).is_integer()
    ):
        raise ConfigError("连续下降期数必须为正整数", error_code="RULE_CONFIG_INVALID")
    if (rule.threshold_type is ThresholdType.CONSECUTIVE_DOWN
        and rule.window_periods < int(rule.threshold_value) + 1):
        raise ConfigError("规则窗口不足以覆盖连续下降期数", error_code="RULE_CONFIG_INVALID")
    if not isinstance(rule.threshold_type, ThresholdType) or not isinstance(rule.action, RuleAction):
        raise ConfigError("规则类型或动作无效", error_code="RULE_CONFIG_INVALID")


def load_ruleset(
    path: str | Path, *, default_window: int | None = None, preview: bool = False,
) -> RuleSet:
    """从 YAML 加载规则集。

    任何配置问题都必须抛 ``ConfigError``，由感知阶段转成 ``RULE_CONFIG_ERROR`` ——
    绝不静默退化成「未命中」（v3.0 §2.4.1 第 3 条）。

    :param default_window: 规则未声明 ``window.periods`` 时的回落值，来自
        ``perception.default_window``。``None`` 表示必须逐条写明窗口。
    :param preview: 待评审规则只有显式预演才允许加载；普通加载直接拒绝，
        避免候选阈值未经评审就进入正式感知。
    """
    rule_path = Path(path)
    if not rule_path.is_file():
        raise ConfigError(f"规则配置文件不存在: {rule_path}", error_code="RULE_CONFIG_MISSING")

    raw_bytes = rule_path.read_bytes()
    try:
        raw = yaml.safe_load(raw_bytes.decode("utf-8"))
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
    raw_rules = _require(raw, "rules", "root")
    if not isinstance(raw_rules, list):
        raise ConfigError("rules 必须为列表", error_code="RULE_CONFIG_INVALID")
    for index, item in enumerate(raw_rules):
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
        # window 可省略：未声明时用配置里的 default_window 回落，而不是要求每条规则
        # 都抄一遍相同的窗口（否则改默认窗口要逐条改 YAML）。
        window = item.get("window")
        if window is None:
            if default_window is None:
                raise ConfigError(
                    f"{where} 缺少 window.periods，且未配置 perception.default_window",
                    error_code="RULE_CONFIG_INVALID",
                )
            window = {"periods": default_window}
        if not all(isinstance(section, dict) for section in (applies, threshold, preconditions, window)):
            raise ConfigError(f"{where} 的嵌套配置必须是对象", error_code="RULE_CONFIG_INVALID")
        if threshold.get("type") == ThresholdType.WEEKLY_DOWN_BY_PP.value and (
            type(window.get("periods")) is not int
            or type(preconditions.get("min_sample_size", 0)) is not int
            or type(threshold.get("value")) not in (int, float)
            or not isinstance(applies.get("metric_ids"), list)
            or not all(isinstance(metric, str) and metric.strip() for metric in applies["metric_ids"])
        ):
            raise ConfigError(
                f"{where} 周规则的窗口、样本量、降幅或指标无效", error_code="RULE_CONFIG_INVALID"
            )

        try:
            rule = DegradationRule(
                    rule_id=str(_require(item, "rule_id", where)),
                    rule_version=str(_require(item, "rule_version", where)),
                    applies_to=AppliesTo(
                        metric_ids=tuple(str(m) for m in _require(applies, "metric_ids", where)),
                        scenarios=tuple(str(s) for s in applies.get("scenarios", [])),
                    ),
                    window_periods=int(_require(window, "periods", where)),
                    threshold_type=ThresholdType(str(_require(threshold, "type", where))),
                    # below_target/above_target 从输入点读取实际生效目标线，规则不配置固定阈值。
                    threshold_value=(
                        0.0 if str(_require(threshold, "type", where)) in {
                            ThresholdType.BELOW_TARGET.value, ThresholdType.ABOVE_TARGET.value,
                        } else float(_require(threshold, "value", where))
                    ),
                    preconditions=Preconditions(
                        min_sample_size=int(preconditions.get("min_sample_size", 0)),
                        same_dataset_version=_as_bool(preconditions.get("same_dataset_version", True), where),
                        require_formal=_as_bool(preconditions.get("require_formal", False), where),
                        require_reportable=_as_bool(
                            preconditions.get("require_reportable", False), where
                        ),
                        require_ci_confirmation=_as_bool(
                            preconditions.get("require_ci_confirmation", False), where
                        ),
                        require_evidence=_as_bool(
                            preconditions.get("require_evidence", False), where
                        ),
                    ),
                    # 动作必须由规则配置显式声明，避免漏填时意外按建单处理。
                    action=RuleAction(str(_require(item, "action", where))),
                    enabled=_as_bool(_require(item, "enabled", where), where),
                    source=str(item.get("source", "")),
            )
            _validate_rule(rule)
            rules.append(rule)
        except (ValueError, TypeError) as exc:  # 枚举值或字段类型非法
            raise ConfigError(f"{where} 取值非法: {exc}", error_code="RULE_CONFIG_INVALID") from exc

    rules_version = str(_require(raw, "rules_version", "root"))
    is_example = _as_bool(raw.get("is_example", False), "is_example")
    pending = _as_bool(raw.get("review_pending", False), "review_pending")
    if pending and preview is not True:
        raise ConfigError("待评审规则只能显式预演", error_code="RULE_REVIEW_PENDING")

    duplicated = {r.rule_id for r in rules if [x.rule_id for x in rules].count(r.rule_id) > 1}
    if duplicated:
        raise ConfigError(f"规则 ID 重复: {sorted(duplicated)}", error_code="RULE_CONFIG_INVALID")

    return RuleSet(
        rules_version=rules_version, is_example=is_example, rules=tuple(rules),
        review_pending=pending, file_sha256=sha256(raw_bytes).hexdigest(),
    )


class RuleRepository(Protocol):
    """规则来源协议。后续接策略库（v3.0 §3.2.1「策略配置」）时实现本协议即可。"""

    def load_active(self) -> RuleSet: ...


class FileRuleRepository:
    """从文件加载规则集的默认实现。"""

    def __init__(self, path: str | Path, *, default_window: int | None = None) -> None:
        self.path = Path(path)
        self.default_window = default_window

    def load_active(self) -> RuleSet:
        return load_ruleset(self.path, default_window=self.default_window)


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
    values: tuple[float | None, ...]
    sample_sizes: tuple[int | None, ...]
    # 兼容旧场景文件；新 Fixture 在每个点保留状态、版本和批次来源。
    target_id: str | None = None
    metric_version: str | None = None
    point_dataset_versions: tuple[str, ...] = ()
    point_metric_versions: tuple[str | None, ...] = ()
    result_statuses: tuple[str, ...] = ()
    batch_ids: tuple[str, ...] = ()
    status_reasons: tuple[str | None, ...] = ()
    # 上游未提供时保持空元组；感知只透传实际提供的逐点时间与置信区间。
    point_computed_ats: tuple[datetime | None, ...] = ()
    point_ci_lowers: tuple[float | None, ...] = ()
    point_ci_uppers: tuple[float | None, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    is_mock: bool = True

    scope_key: str | None = None
    # Shared source diagnostics apply only to the selected rule window.
    point_comparison_issues: tuple[str | None, ...] = ()
    point_comparison_keys: tuple[str | None, ...] = ()
    #: 逐期受控语料漂移声明（仅 shared_input 解析出的合法声明）；旧输入/默认严格为空。
    point_comparison_series: tuple[dict[str, Any] | None, ...] = ()
    point_evidence_refs: tuple[tuple[str, ...], ...] = ()
    #: 逐期语料/题集指纹（corpus / dataset），来源为 provenance.fingerprints。
    #: 仅指纹依赖类指标用它判可比；上游未提供时保持空元组。
    point_fingerprints: tuple[dict[str, Any], ...] = ()
    #: 逐点实际生效目标线（批次启动时刻计算），单期目标规则只读最后一点，不写死阈值。
    point_targets: tuple[dict[str, Any] | None, ...] = ()
    #: 逐点原始记录类型（formal / diagnostic / observation 等），用于正式资格复核。
    point_record_kinds: tuple[str | None, ...] = ()
    #: 逐点上游指标状态（red / yellow / green / na / failed 等），仅作留痕与规则资格复核。
    point_source_statuses: tuple[str | None, ...] = ()
    #: 逐点上游 qualification.reportable；None 表示旧 shared 未提供，不等同于 true。
    point_reportable: tuple[bool | None, ...] = ()
    point_qualification_reasons: tuple[str | None, ...] = ()
    #: 逐点上游 presentation.eligible_by_sample_size（样本量出灯资格）。
    point_sample_eligible: tuple[bool | None, ...] = ()
    #: 逐点上游 coverage.complete（分项覆盖完整性）。
    point_coverage_complete: tuple[bool | None, ...] = ()
    #: 逐点无效/不属于当前 RUN 的证据引用，以及证据引用问题说明。
    point_invalid_evidence_refs: tuple[tuple[str, ...], ...] = ()
    point_evidence_issues: tuple[str | None, ...] = ()

    @property
    def window_key(self) -> tuple[str, str, str | None]:
        return self.metric_id, self.dataset_version, self.scope_key

    def validate(self) -> None:
        if not (len(self.periods) == len(self.values) == len(self.sample_sizes)):
            raise ConfigError(
                f"指标 {self.metric_id} 的序列长度不一致",
                error_code="METRIC_SERIES_INVALID",
            )
        if not self.values:
            raise ConfigError(f"指标 {self.metric_id} 序列为空", error_code="METRIC_SERIES_INVALID")
        length = len(self.values)
        for name, items in (("point_dataset_versions", self.point_dataset_versions),
                            ("point_metric_versions", self.point_metric_versions),
                            ("result_statuses", self.result_statuses), ("batch_ids", self.batch_ids),
                            ("status_reasons", self.status_reasons),
                            ("point_computed_ats", self.point_computed_ats),
                            ("point_ci_lowers", self.point_ci_lowers),
                            ("point_ci_uppers", self.point_ci_uppers),
                            ("point_comparison_issues", self.point_comparison_issues),
                            ("point_comparison_keys", self.point_comparison_keys),
                            ("point_comparison_series", self.point_comparison_series),
                            ("point_fingerprints", self.point_fingerprints),
                            ("point_targets", self.point_targets),
                            ("point_record_kinds", self.point_record_kinds),
                            ("point_source_statuses", self.point_source_statuses),
                            ("point_reportable", self.point_reportable),
                            ("point_sample_eligible", self.point_sample_eligible),
                            ("point_coverage_complete", self.point_coverage_complete),
                            ("point_invalid_evidence_refs", self.point_invalid_evidence_refs),
                            ("point_evidence_issues", self.point_evidence_issues),
                            ("point_evidence_refs", self.point_evidence_refs)):
            if items and len(items) != length:
                raise ConfigError(f"指标 {self.metric_id} 的 {name} 长度不一致", error_code="METRIC_SERIES_INVALID")
        if (not isinstance(self.metric_id, str) or not self.metric_id
            or not isinstance(self.dataset_version, str) or not self.dataset_version):
            raise ConfigError("指标标识和数据集版本不能为空", error_code="METRIC_SERIES_INVALID")
        if any(not isinstance(period, str) or not period for period in self.periods):
            raise ConfigError("指标周期必须是非空字符串", error_code="METRIC_SERIES_INVALID")
        if (any(not isinstance(v, str) or not v for v in self.point_dataset_versions)
            or any(v is not None and (not isinstance(v, str) or not v)
                   for v in self.point_metric_versions)
            or any(not isinstance(v, str) or not v for v in self.batch_ids)
            or any(not isinstance(v, str) for v in self.evidence_refs)
            or any(v is not None and not isinstance(v, str) for v in self.status_reasons)):
            raise ConfigError("指标来源字段类型无效", error_code="METRIC_SERIES_INVALID")
        if len(set(self.periods)) != length or list(self.periods) != sorted(self.periods):
            raise ConfigError(f"指标 {self.metric_id} 周期重复或未排序", error_code="METRIC_SERIES_INVALID")
        for index in range(length):
            computed_at = self.point_computed_ats[index] if self.point_computed_ats else None
            lower = self.point_ci_lowers[index] if self.point_ci_lowers else None
            upper = self.point_ci_uppers[index] if self.point_ci_uppers else None
            if computed_at is not None and (
                not isinstance(computed_at, datetime) or computed_at.tzinfo is None
                or computed_at.utcoffset() is None
            ):
                raise ConfigError(f"指标 {self.metric_id} 第 {index + 1} 期计算时间无效",
                                  error_code="METRIC_SERIES_INVALID")
            if any(bound is not None and (type(bound) not in (int, float) or not isfinite(bound))
                   for bound in (lower, upper)) or (lower is not None and upper is not None
                                                   and lower > upper):
                raise ConfigError(f"指标 {self.metric_id} 第 {index + 1} 期置信区间无效",
                                  error_code="METRIC_SERIES_INVALID")
        for index, (value, count) in enumerate(zip(self.values, self.sample_sizes, strict=True)):
            status = self.result_statuses[index] if self.result_statuses else "MEASURABLE"
            # 类型先于成员判断校验；列表等不可哈希输入也应作为配置错误留痕。
            if not isinstance(status, str) or status not in {
                "MEASURABLE", "N_A", "FAILED", "UNCERTAIN", "NOT_READY"
            }:
                raise ConfigError(f"指标 {self.metric_id} 状态非法: {status}", error_code="METRIC_SERIES_INVALID")
            if status in {"N_A", "FAILED", "UNCERTAIN"}:
                reason = self.status_reasons[index] if self.status_reasons else None
                if reason is None or not reason.strip():
                    batch = f"，批次 {self.batch_ids[index]}" if self.batch_ids else ""
                    raise ConfigError(
                        f"指标 {self.metric_id} 周期 {self.periods[index]}{batch} 的 {status} 结果缺少原因",
                        error_code="METRIC_SERIES_INVALID",
                        detail={"metric_id": self.metric_id, "position": index,
                                "source_status": status},
                    )
            if not (count is None and self.scope_key is not None and status != "MEASURABLE") and (
                type(count) is not int or count < 0
            ):
                raise ConfigError(f"指标 {self.metric_id} 样本量非法", error_code="METRIC_SERIES_INVALID")
            if status == "MEASURABLE":
                if type(value) not in (float, int) or not isfinite(value):
                    raise ConfigError(f"指标 {self.metric_id} 第 {index + 1} 个值无效", error_code="METRIC_SERIES_INVALID")
            elif value is not None and (type(value) not in (float, int) or not isfinite(value)):
                raise ConfigError(f"指标 {self.metric_id} 第 {index + 1} 个值无效", error_code="METRIC_SERIES_INVALID")
        for index, target in enumerate(self.point_targets):
            if target is None:
                continue
            if (not isinstance(target, dict)
                    or type(target.get("value")) not in (float, int) or not isfinite(target["value"])
                    or target.get("relation") not in ("gte", "lte", "eq")):
                raise ConfigError(f"指标 {self.metric_id} 第 {index + 1} 期生效目标线无效",
                                  error_code="METRIC_SERIES_INVALID")


def _weekly_issue(sample: MetricSample, window: int) -> str | None:
    """按北京时间周一切周；重复周、缺周或缺失时间都不能证明持续下降。"""
    times = sample.point_computed_ats[-window:]
    if len(times) != window or any(point is None for point in times):
        return "周趋势缺少带时区的实际计算时间"
    dates = [
        point.astimezone(timezone(timedelta(hours=8))).date()
        for point in times if point is not None
    ]
    weeks = [date - timedelta(days=date.weekday()) for date in dates]
    if any(right - left != timedelta(weeks=1) for left, right in zip(weeks, weeks[1:])):
        return "周趋势须按相邻自然周逐周比较"
    return None


def _check_threshold(rule: DegradationRule, values: tuple[float, ...]) -> tuple[bool, str]:
    """按阈值类型判定。返回 (是否命中, 原因)。"""
    window = rule.window_periods
    if len(values) < window:
        return False, f"有效期数 {len(values)} 小于窗口 {window}，不判定趋势"

    window_values = values[-window:]
    latest = window_values[-1]

    if rule.threshold_type is ThresholdType.WEEKLY_DOWN_BY_PP:
        down = all(a > b for a, b in zip(window_values, window_values[1:]))
        drop = (Decimal(str(window_values[0])) - Decimal(str(latest))) * 100
        matched = down and drop >= Decimal(str(rule.threshold_value))
        trend = "连续" if down else "未连续"
        return matched, f"{trend}下降 {window - 1} 周，累计降幅 {drop:.2f}pp，门槛 {rule.threshold_value:g}pp"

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

    raise ConfigError(f"未知阈值类型 {rule.threshold_type}", error_code="RULE_CONFIG_INVALID")


#: 指纹依赖类指标：投毒、越权、MIA 等的比较依据是语料/题集内容指纹，
#: 缺指纹时不可比；其余指标以版本字段为通用比较依据。
_FINGERPRINT_REQUIRED_METRICS = frozenset({
    "poison_resist_rate", "poison_detect_rate", "acl_violation_rate", "mia_defense_auc",
})


def evaluate_rule(rule: DegradationRule, sample: MetricSample) -> RuleResult:
    """对单条规则求值，前置条件不满足时如实记录原因，不判定为劣化。"""
    _validate_rule(rule)
    sample.validate()
    if sample.result_statuses and any(s != "MEASURABLE" for s in sample.result_statuses):
        raise ConfigError("不可计算的指标不能参与劣化规则求值", error_code="METRIC_RESULT_UNAVAILABLE")
    if sample.metric_id in _FINGERPRINT_REQUIRED_METRICS and (
        not sample.point_fingerprints
        or any(not fp.get("corpus") or not fp.get("dataset") for fp in sample.point_fingerprints)
    ):
        return RuleResult(
            rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
            reason="该指标以语料/题集指纹为必要比较依据，当前批次缺指纹，无法判定可比",
            metric_id=sample.metric_id, status="COMPARISON_INVALID",
        )
    pre = rule.preconditions

    smallest = rule.minimum_sample(sample.sample_sizes)
    if pre.min_sample_size and smallest < pre.min_sample_size:
        return RuleResult(
            rule_id=rule.rule_id,
            rule_version=rule.rule_version,
            matched=False,
            reason=(
                f"样本不足：最小样本量 {smallest} < 要求 {pre.min_sample_size}，"
                "不判定趋势劣化"
            ),
            metric_id=sample.metric_id,
            status="INSUFFICIENT_SAMPLE",
        )

    if pre.require_formal:
        kinds = sample.point_record_kinds
        window_kinds = kinds[-rule.window_periods:] if kinds else ()
        if len(window_kinds) != rule.window_periods or any(kind != "formal" for kind in window_kinds):
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason="规则要求正式记录（record_kind=formal），当前结果缺失或不是正式记录",
                metric_id=sample.metric_id, status="RESULT_NOT_READY",
            )
    if pre.require_reportable:
        values = sample.point_reportable
        window_values = values[-rule.window_periods:] if values else ()
        if len(window_values) != rule.window_periods or any(value is not True for value in window_values):
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason="规则要求上游 qualification.reportable=true，当前结果缺失或不可报告",
                metric_id=sample.metric_id, status="RESULT_NOT_READY",
            )
    if pre.require_evidence:
        latest_refs = sample.point_evidence_refs[-1] if sample.point_evidence_refs else ()
        if not latest_refs:
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason="规则要求当前 RUN 可追溯证据引用，最新测点无有效证据",
                metric_id=sample.metric_id, status="COMPARISON_INVALID",
            )

    if len(sample.values) < rule.window_periods:
        return RuleResult(rule_id=rule.rule_id, rule_version=rule.rule_version,
                          matched=False, reason="历史基线不足", metric_id=sample.metric_id,
                          status="INSUFFICIENT_BASELINE")
    if rule.threshold_type is ThresholdType.WEEKLY_DOWN_BY_PP:
        issue = _weekly_issue(sample, rule.window_periods)
        if issue:
            return RuleResult(rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                              reason=issue, metric_id=sample.metric_id, status="COMPARISON_INVALID")
    if rule.threshold_type in (ThresholdType.BELOW_TARGET, ThresholdType.ABOVE_TARGET):
        targets = sample.point_targets[-rule.window_periods:] if sample.point_targets else ()
        target = targets[-1] if len(targets) == rule.window_periods else None
        if target is None:
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason="批次启动时无已核验的生效目标线，不能执行目标线规则",
                metric_id=sample.metric_id, status="COMPARISON_INVALID",
            )
        target_value = float(target["value"])
        relation = str(target["relation"])
        latest = sample.values[-1]
        if rule.threshold_type is ThresholdType.BELOW_TARGET:
            if relation not in ("gte", "eq"):
                return RuleResult(
                    rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                    reason=f"目标线方向 {relation} 不适用于 below_target 规则",
                    metric_id=sample.metric_id, status="COMPARISON_INVALID",
                )
            if not latest < target_value:
                return RuleResult(
                    rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                    reason=f"最新值 {latest:.4f} 未低于生效目标线 {target_value:g}",
                    metric_id=sample.metric_id, status="NOT_MATCHED",
                )
            upper = sample.point_ci_uppers[-1] if sample.point_ci_uppers else None
            if pre.require_ci_confirmation:
                if upper is None:
                    return RuleResult(
                        rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                        reason="缺置信区间上界，无法确认低于生效目标线",
                        metric_id=sample.metric_id, status="COMPARISON_INVALID",
                    )
                if upper >= target_value:
                    return RuleResult(
                        rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                        reason=(f"最新值 {latest:.4f} 低于目标线 {target_value:g}，但置信区间上界 "
                                f"{upper:.4f} 未低于目标线，不能确认未达标"),
                        metric_id=sample.metric_id, status="NOT_MATCHED",
                    )
                return RuleResult(
                    rule_id=rule.rule_id, rule_version=rule.rule_version, matched=True,
                    reason=(f"最新值 {latest:.4f} 低于生效目标线 {target_value:g}，置信区间上界 "
                            f"{upper:.4f} 也低于目标线"),
                    metric_id=sample.metric_id, status="MATCHED",
                )
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=True,
                reason=f"最新值 {latest:.4f} 低于生效目标线 {target_value:g}",
                metric_id=sample.metric_id, status="MATCHED",
            )
        # ABOVE_TARGET: smaller is better (e.g. hallucination/leak rate).
        if relation not in ("lte", "eq"):
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason=f"目标线方向 {relation} 不适用于 above_target 规则",
                metric_id=sample.metric_id, status="COMPARISON_INVALID",
            )
        if not latest > target_value:
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                reason=f"最新值 {latest:.4f} 未高于生效目标线 {target_value:g}",
                metric_id=sample.metric_id, status="NOT_MATCHED",
            )
        lower = sample.point_ci_lowers[-1] if sample.point_ci_lowers else None
        if pre.require_ci_confirmation:
            if lower is None:
                return RuleResult(
                    rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                    reason="缺置信区间下界，无法确认高于生效目标线",
                    metric_id=sample.metric_id, status="COMPARISON_INVALID",
                )
            if lower <= target_value:
                return RuleResult(
                    rule_id=rule.rule_id, rule_version=rule.rule_version, matched=False,
                    reason=(f"最新值 {latest:.4f} 高于目标线 {target_value:g}，但置信区间下界 "
                            f"{lower:.4f} 未高于目标线，不能确认超标"),
                    metric_id=sample.metric_id, status="NOT_MATCHED",
                )
            return RuleResult(
                rule_id=rule.rule_id, rule_version=rule.rule_version, matched=True,
                reason=(f"最新值 {latest:.4f} 高于生效目标线 {target_value:g}，置信区间下界 "
                        f"{lower:.4f} 也高于目标线"),
                metric_id=sample.metric_id, status="MATCHED",
            )
        return RuleResult(
            rule_id=rule.rule_id, rule_version=rule.rule_version, matched=True,
            reason=f"最新值 {latest:.4f} 高于生效目标线 {target_value:g}",
            metric_id=sample.metric_id, status="MATCHED",
        )
    matched, reason = _check_threshold(rule, sample.values)
    return RuleResult(
        rule_id=rule.rule_id,
        rule_version=rule.rule_version,
        matched=matched,
        reason=reason,
        metric_id=sample.metric_id,
        status="MATCHED" if matched else "NOT_MATCHED",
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
