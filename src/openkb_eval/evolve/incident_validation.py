"""跨 Perception 实现共用的 Incident 判定窗口校验。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import Incident
from openkb_eval.evolve.incident_merge import MatchedTrigger


class WindowRule(Protocol):
    window_periods: int

    def ref(self) -> str: ...


class WindowSample(Protocol):
    dataset_version: str
    periods: tuple[str, ...]
    values: tuple[float | None, ...]
    sample_sizes: tuple[int | None, ...]


def validate_incident_window(
    incident: Incident,
    matched_triggers: Sequence[MatchedTrigger],
    matched_rules: Sequence[WindowRule],
    matched_samples: Mapping[tuple[str, str, str | None], WindowSample],
) -> None:
    """逐条真实命中校验规则尾窗；合并后的快照也须通过同一检查。"""
    if len(matched_triggers) != len(matched_rules):
        raise ConfigError("建单规则与命中配对数量不一致", error_code="INCIDENT_WINDOW_INCOMPLETE")
    windows = {(entry.metric_id, entry.dataset_version, entry.scope_key): entry
               for entry in incident.metric_window}
    if len(windows) != len(incident.metric_window):
        raise ConfigError("Incident 包含重复指标窗口", error_code="INCIDENT_WINDOW_INCOMPLETE")
    for match, rule in zip(matched_triggers, matched_rules, strict=True):
        key = (match.metric_id, match.dataset_version, match.scope_key)
        sample = matched_samples.get(key)
        entry = windows.get(key)
        valid_pair = (sample is not None and entry is not None
                      and match.rule_ref == rule.ref()
                      and sample.dataset_version == match.dataset_version)
        periods = [point.period for point in entry.points] if entry is not None else []
        expected = (list(zip(sample.periods[-rule.window_periods:],
                             sample.values[-rule.window_periods:],
                             sample.sample_sizes[-rule.window_periods:], strict=True))
                    if sample is not None else [])
        observed = {point.period: point for point in entry.points} if entry is not None else {}
        if (not valid_pair or len(expected) != rule.window_periods
                or len(periods) < rule.window_periods
                or periods != sorted(set(periods))
                or any((period not in observed
                        or observed[period].value != value
                        or observed[period].sample_size != count)
                       for period, value, count in expected)):
            raise ConfigError(
                f"Incident 缺少规则 {rule.ref()} 判定所需的完整窗口",
                error_code="INCIDENT_WINDOW_INCOMPLETE",
                detail={"metric_id": match.metric_id, "rule_ref": rule.ref(),
                        "required_periods": rule.window_periods,
                        "observed_periods": periods},
            )
