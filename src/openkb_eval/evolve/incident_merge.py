"""metric_drop Incident 的确定性键、合并核心与内存测试存储。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from threading import RLock
from typing import Callable, Literal, Protocol

from openkb_eval.agent_core.models import Incident, IncidentStatus, TriggerType


@dataclass(frozen=True)
class MatchedTrigger:
    """一条真实规则命中；保留指标与规则的配对，不能由两组列表作笛卡尔积。"""

    metric_id: str
    dataset_version: str
    rule_ref: str
    window_start: str
    scope_key: str | None = None


def metric_drop_keys(target_id: str, matches: tuple[MatchedTrigger, ...]) -> tuple[str, ...]:
    """为真实命中配对生成触发键及未关闭事件的归属键。

    触发键采用 v3.2 建议的五个业务字段；归属键省去窗口起点，使新窗口
    能找到同一活动事件。JSON 数组编码避免分隔符在业务 ID 中造成碰撞。
    """
    if not isinstance(target_id, str) or not target_id.strip() or not matches:
        raise ValueError("目标和命中配对必须非空")
    keys: set[str] = set()
    for match in matches:
        parts = (match.metric_id, match.dataset_version, match.rule_ref, match.window_start)
        if any(not isinstance(part, str) or not part.strip() for part in parts):
            raise ValueError("命中配对包含空指标、版本、规则或窗口起点")
        group = [target_id, match.metric_id, match.dataset_version, match.rule_ref]
        namespace = "metric_drop:scoped:" if match.scope_key is not None else "metric_drop:"
        if match.scope_key is not None:
            group.append(match.scope_key)
        keys.add(namespace + "active:" + json.dumps(group, ensure_ascii=False, separators=(",", ":")))
        keys.add(namespace + "trigger:" + json.dumps(
            [*group, match.window_start], ensure_ascii=False, separators=(",", ":")))
    return tuple(sorted(keys))


@dataclass(frozen=True)
class IncidentResolution:
    """本轮解析结果；replayed 表示同一 run_id、同一输入的重复提交。"""

    incident: Incident
    disposition: Literal["created", "merged", "replayed"]


class IncidentMergeConflict(ValueError):
    """合并前提不成立；调用方应显式留痕，不得回退为创建新事件。"""


class IncidentStore(Protocol):
    """感知阶段依赖的最小原子接口；真实运行须检查 durable。"""

    @property
    def durable(self) -> bool:
        """是否能跨进程重启恢复已提交的事件。"""
        ...

    def resolve(
        self, draft: Incident, *, keys: tuple[str, ...], run_id: str,
        validate_resolved: Callable[[Incident], None] | None = None,
    ) -> IncidentResolution:
        """按业务键原子解析；validate_resolved 只能做无副作用的校验。"""
        ...


def _unique(existing: list[str], incoming: list[str]) -> list[str]:
    """稳定去重：保留首次出现顺序，避免同一输入重放改变输出。"""
    return list(dict.fromkeys([*existing, *incoming]))


def _prepare_request(draft: Incident, keys: tuple[str, ...], run_id: str) -> tuple[tuple[str, ...], str]:
    """统一内存与持久化存储的准入和重放判定口径。"""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id 必须是非空字符串")
    if not keys or any(not isinstance(key, str) or not key.strip() for key in keys):
        raise ValueError("至少需要一个非空的显式业务键")
    if draft.trigger_type is not TriggerType.METRIC_DROP or draft.status is not IncidentStatus.OPEN:
        raise ValueError("Incident 存储目前只接收 open 状态的 metric_drop 草案")
    _validate_metric_draft(draft)
    normalized = tuple(sorted(set(keys)))
    payload = draft.model_dump(mode="json")
    # 事件 ID 和触发时间由运行过程生成；同一 run_id 重试时可变化，
    # 不应把相同指标事实与规则配置误判为不同输入。
    payload.pop("incident_id")
    payload.pop("triggered_at")
    # Keep pre-scope fingerprints stable when replaying a legacy persisted run.
    for window in payload["metric_window"]:
        if window.get("scope_key") is None:
            window.pop("scope_key", None)
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return normalized, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_metric_draft(draft: Incident) -> None:
    """Incident 公共模型允许非指标入口为空；此存储只处理指标劣化。"""
    if not draft.incident_id or not draft.target_id or not draft.metric_window or not draft.rule_refs:
        raise ValueError("metric_drop 草案缺少事件、目标、指标窗口或规则引用")
    window_keys = [(entry.metric_id, entry.dataset_version, entry.scope_key) for entry in draft.metric_window]
    if len(set(window_keys)) != len(window_keys):
        raise ValueError("metric_drop 草案包含重复的指标/数据集窗口")
    if (len(set(draft.metric_ids)) != len(draft.metric_ids)
            or set(draft.metric_ids) != {entry.metric_id for entry in draft.metric_window}
            or set(draft.dataset_versions) != {entry.dataset_version for entry in draft.metric_window}):
        raise ValueError("metric_drop 草案的指标或数据集列表与窗口不一致")
    for entry in draft.metric_window:
        periods = [point.period for point in entry.points]
        if len(set(periods)) != len(periods) or periods != sorted(periods):
            raise ValueError(f"指标 {entry.metric_id} 的周期重复或未排序")


def _merge(existing: Incident, draft: Incident) -> Incident:
    """先在副本上计算；任何冲突都不能改变已存事件。"""
    if existing.target_id != draft.target_id or existing.trigger_type != draft.trigger_type:
        raise IncidentMergeConflict("同一业务键指向不同目标或触发类型")
    if existing.status not in (IncidentStatus.OPEN, IncidentStatus.ASSIGNED):
        # 正式存储在 ignored / closed 时释放活动键；若仍命中旧键，视为状态与键归属冲突。
        raise IncidentMergeConflict(f"事件状态 {existing.status.value} 不允许合并")
    if (existing.capability_snapshot_ref is not None and draft.capability_snapshot_ref is not None
            and existing.capability_snapshot_ref != draft.capability_snapshot_ref):
        raise IncidentMergeConflict("能力快照引用冲突，不能静默覆盖")

    # 兼容历史事件模型及其子类；合并后使用字段更完整的模型。
    model_type = type(draft) if issubclass(type(draft), type(existing)) else type(existing)
    merged = model_type.model_validate(existing.model_dump(mode="python"))
    by_window = {(entry.metric_id, entry.dataset_version, entry.scope_key): entry
                 for entry in merged.metric_window}
    for incoming in draft.metric_window:
        window_key = (incoming.metric_id, incoming.dataset_version, incoming.scope_key)
        current = by_window.get(window_key)
        if current is None:
            copied = incoming.model_copy(deep=True)
            merged.metric_window.append(copied)
            by_window[window_key] = copied
            continue
        # 同一窗口的已知来源不能冲突；未知来源 (null) 可由后续真实观测补齐。
        for field_name in ("metric_version",):
            old = getattr(current, field_name, None)
            new = getattr(incoming, field_name, None)
            if old is not None and new is not None and old != new:
                raise IncidentMergeConflict(f"指标 {incoming.metric_id} 的 {field_name} 来源冲突")
            if old is None and new is not None and hasattr(current, field_name):
                setattr(current, field_name, new)
        by_period = {point.period: point for point in current.points}
        for point in incoming.points:
            previous = by_period.get(point.period)
            if previous is None:
                copied = point.model_copy(deep=True)
                current.points.append(copied)
                by_period[point.period] = copied
            elif previous.value != point.value or previous.sample_size != point.sample_size:
                raise IncidentMergeConflict(
                    f"指标 {incoming.metric_id} 数据集 {incoming.dataset_version} "
                    f"周期 {point.period} 的观察值冲突")
            else:
                for field_name in ("batch_id", "computed_at", "ci_lower", "ci_upper"):
                    old = getattr(previous, field_name, None)
                    new = getattr(point, field_name, None)
                    if old is not None and new is not None and old != new:
                        raise IncidentMergeConflict(
                            f"指标 {incoming.metric_id} 周期 {point.period} 的 {field_name} 来源冲突")
                    if old is None and new is not None and hasattr(previous, field_name):
                        setattr(previous, field_name, new)
        current.points.sort(key=lambda point: point.period)
        if hasattr(current, "batch_id"):
            # 跨批次合并后窗口不再具有单一 batch_id；逐点来源仍完整保留。
            batch_ids = {getattr(point, "batch_id", None) for point in current.points}
            current.batch_id = next(iter(batch_ids)) if len(batch_ids) == 1 else None

    merged.metric_ids = _unique(merged.metric_ids, draft.metric_ids)
    merged.dataset_versions = _unique(merged.dataset_versions, draft.dataset_versions)
    merged.rule_refs = _unique(merged.rule_refs, draft.rule_refs)
    merged.evidence_refs = _unique(merged.evidence_refs, draft.evidence_refs)
    # 事件 ID、首次触发时间、状态和原始摘要保持不变；各轮草案作为观察记录保存。
    # 保留传入模型的可选窗口字段，不在合并返回时降型。
    return model_type.model_validate(merged.model_dump(mode="python"))


class InMemoryIncidentStore:
    """Mock 候选存储；锁覆盖查询和提交，验证单进程内的原子幂等。"""

    durable = False

    def __init__(self) -> None:
        self._lock = RLock()
        self._incidents: dict[str, Incident] = {}
        self._key_owner: dict[str, str] = {}
        self._runs: dict[str, tuple[tuple[str, ...], str, str]] = {}
        self._observations: dict[str, list[tuple[str, Incident]]] = {}

    def resolve(
        self, draft: Incident, *, keys: tuple[str, ...], run_id: str,
        validate_resolved: Callable[[Incident], None] | None = None,
    ) -> IncidentResolution:
        normalized, fingerprint = _prepare_request(draft, keys, run_id)
        with self._lock:
            previous_run = self._runs.get(run_id)
            if previous_run is not None:
                if previous_run[:2] != (normalized, fingerprint):
                    raise IncidentMergeConflict("同一 run_id 使用了不同的键或事件草案")
                incident = self._incidents[previous_run[2]].model_copy(deep=True)
                if validate_resolved is not None:
                    validate_resolved(incident)
                return IncidentResolution(incident, "replayed")

            owners = {self._key_owner[key] for key in normalized if key in self._key_owner}
            if len(owners) > 1:
                raise IncidentMergeConflict("本轮多个命中键分别指向不同历史事件")
            if not owners:
                if draft.incident_id in self._incidents:
                    raise IncidentMergeConflict("incident_id 已被其他事件占用")
                incident = draft.model_copy(deep=True)
                disposition: Literal["created", "merged", "replayed"] = "created"
            else:
                incident_id = next(iter(owners))
                incident = _merge(self._incidents[incident_id], draft)
                disposition = "merged"

            _validate_metric_draft(incident)
            if validate_resolved is not None:
                validate_resolved(incident)
            # 所有检查通过后一次性提交；冲突不会占用键、run_id 或追加观察记录。
            self._incidents[incident.incident_id] = incident
            for key in normalized:
                self._key_owner[key] = incident.incident_id
            self._runs[run_id] = (normalized, fingerprint, incident.incident_id)
            self._observations.setdefault(incident.incident_id, []).append(
                (run_id, draft.model_copy(deep=True)))
            return IncidentResolution(incident.model_copy(deep=True), disposition)

    def get(self, incident_id: str) -> Incident | None:
        """回读隔离副本；调用方不能修改存储内的事件。"""
        with self._lock:
            incident = self._incidents.get(incident_id)
            return incident.model_copy(deep=True) if incident is not None else None

    def run_ids(self, incident_id: str) -> tuple[str, ...]:
        """返回关联运行，仅用于候选审计与测试，不替代 AgentRunLog。"""
        with self._lock:
            return tuple(run_id for run_id, _ in self._observations.get(incident_id, []))
