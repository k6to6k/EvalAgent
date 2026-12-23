"""Read SQLite v1.3 metric scopes without writing to the shared database."""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerType
from openkb_eval.evolve.rules import MetricSample, RuleSet
from openkb_eval.evolve.stages.perception import PerceptionInput

#: 共享库中由本地模拟/离线运行时写入的 operator；这些批次不得进入正式趋势。
_MOCK_OPERATORS = frozenset({"mock-handoff", "agent-offline"})

#: 受控语料漂移实验序列（provenance.comparison_series）的契约常量。
#: 字段与语义见 docs/语料增长趋势可比性方案_智能体组提案.md 与
#: docs/corpus_growth_trend_contract.md；扩展策略/版本/轴时必须显式升级版本。
COMPARISON_SERIES_POLICY = "controlled_corpus_drift"
COMPARISON_SERIES_VERSION = 1
COMPARISON_SERIES_AXES = frozenset({"snapshot_version"})
#: 评测侧 2026-12-23 回复：跨语料版本比较只授权三项 recall 指标。
#: 上游声明只作为候选；实际授权 = 上游 metric_ids ∩ 本固定范围，即使上游
#: 把 ndcg 等写入声明，也不得跨语料比较。
COMPARISON_SERIES_ALLOWED_METRICS = frozenset({
    "recall_in_domain", "recall_cross_domain", "recall_multi_hop",
})
_COMPARISON_SERIES_KEYS = frozenset({
    "series_id", "policy", "version", "corpus_axis", "metric_ids",
})


@dataclass(frozen=True)
class ComparisonSeries:
    """一条显式声明的受控语料漂移序列（仅允许在声明完整且指标获授权时生效）。"""

    series_id: str
    policy: str
    version: int
    corpus_axis: str
    metric_ids: tuple[str, ...]

    def authorizes(self, metric_id: str) -> bool:
        return metric_id in COMPARISON_SERIES_ALLOWED_METRICS and metric_id in self.metric_ids

    @property
    def effective_metric_ids(self) -> tuple[str, ...]:
        """Declared ∩ local allowlist (only these may use the controlled key)."""
        return tuple(sorted(set(self.metric_ids) & COMPARISON_SERIES_ALLOWED_METRICS))

    @property
    def out_of_scope_metric_ids(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.metric_ids) - COMPARISON_SERIES_ALLOWED_METRICS))

    def as_dict(self) -> dict[str, Any]:
        """Exact upstream wire shape (5 keys); safe to persist/re-parse."""
        return {
            "series_id": self.series_id,
            "policy": self.policy,
            "version": self.version,
            "corpus_axis": self.corpus_axis,
            "metric_ids": list(self.metric_ids),
        }

    def as_report_dict(self) -> dict[str, Any]:
        """Wire declaration plus local allowlist intersection for reports."""
        return {
            **self.as_dict(),
            "local_allowed_metric_ids": sorted(COMPARISON_SERIES_ALLOWED_METRICS),
            "effective_metric_ids": list(self.effective_metric_ids),
            "out_of_scope_metric_ids": list(self.out_of_scope_metric_ids),
        }


def parse_comparison_series(value: Any) -> tuple[ComparisonSeries | None, str | None]:
    """Parse ``provenance.comparison_series``.

    Returns ``(None, None)`` when the optional field is absent and
    ``(None, reason)`` when it is present but invalid.  Invalid declarations are
    never silently accepted: callers append ``reason`` to ``comparison_issue``
    and fall back to the original strict comparison key.
    """
    if value is None:
        return None, None
    prefix = "comparison_series 声明无效："
    if not isinstance(value, dict):
        return None, prefix + "必须为对象，退回原始语料指纹严格比较"
    unknown = sorted(set(value) - _COMPARISON_SERIES_KEYS)
    if unknown:
        return None, prefix + f"含未知字段 {unknown}，退回原始语料指纹严格比较"
    missing = [key for key in ("series_id", "policy", "version", "corpus_axis", "metric_ids")
               if key not in value]
    if missing:
        return None, prefix + f"缺少字段 {missing}，退回原始语料指纹严格比较"
    series_id = value.get("series_id")
    if not isinstance(series_id, str) or not series_id.strip():
        return None, prefix + "series_id 必须为非空字符串，退回原始语料指纹严格比较"
    policy = value.get("policy")
    if policy != COMPARISON_SERIES_POLICY:
        return None, prefix + (
            f"policy 只允许 {COMPARISON_SERIES_POLICY}（实际 {policy!r}），"
            "退回原始语料指纹严格比较"
        )
    version = value.get("version")
    if type(version) is not int or version != COMPARISON_SERIES_VERSION:
        return None, prefix + (
            f"version 只允许 {COMPARISON_SERIES_VERSION}（实际 {version!r}），"
            "退回原始语料指纹严格比较"
        )
    corpus_axis = value.get("corpus_axis")
    if not isinstance(corpus_axis, str) or corpus_axis not in COMPARISON_SERIES_AXES:
        return None, prefix + (
            f"corpus_axis 只允许 {sorted(COMPARISON_SERIES_AXES)}（实际 {corpus_axis!r}），"
            "退回原始语料指纹严格比较"
        )
    metric_ids = value.get("metric_ids")
    if (not isinstance(metric_ids, list) or not metric_ids
            or any(not isinstance(item, str) or not item.strip() for item in metric_ids)):
        return None, prefix + "metric_ids 必须为非空指标名列表，退回原始语料指纹严格比较"
    normalized = [item.strip() for item in metric_ids]
    if len(set(normalized)) != len(normalized):
        return None, prefix + "metric_ids 不能重复，退回原始语料指纹严格比较"
    return ComparisonSeries(
        series_id=series_id.strip(), policy=policy, version=version,
        corpus_axis=corpus_axis, metric_ids=tuple(sorted(normalized)),
    ), None


@dataclass(frozen=True)
class EffectiveTarget:
    value: float
    relation: str
    tolerance_pp: float
    source: str
    effective_from: str
    effective_to: str | None

    @property
    def comparison_key(self) -> tuple[str, float, str, float]:
        return self.source, self.value, self.relation, self.tolerance_pp


@dataclass(frozen=True)
class SharedPoint:
    run_code: str  # Matches batch_id only for the executor's new linked batches.
    task_id: str | None
    diagnostic_id: str | None
    diagnostic_origin: bool
    started_at: datetime | None
    computed_at: datetime | None
    metric_id: str
    metric_run_id: str | None
    scope_key: str
    datasets: tuple[str, ...]
    dataset_versions: dict[str, str]
    track: str | None
    question_source: str | None
    unit: str | None
    record_kind: str | None
    source_status: str | None
    source_reason: str | None
    status: str
    reason: str | None
    value: float | None
    sample: dict[str, int | None]
    ci: tuple[float | None, float | None]
    metric_versions: dict[str, str]
    fingerprints: dict[str, dict[str, str | None]]
    effective_target: EffectiveTarget | None
    comparison_issue: str | None
    evidence_refs: tuple[str, ...]
    corpus_fingerprint_source: str | None = None
    #: 上游 qualification.reportable 的显式值；旧 shared 可能没有该字段（None）。
    reportable: bool | None = None
    qualification_reason: str | None = None
    #: 上游 presentation.eligible_by_sample_size 的显式值（样本量出灯资格）。
    sample_eligible: bool | None = None
    #: 上游 coverage.complete 的显式值（分项覆盖完整性）。
    coverage_complete: bool | None = None
    #: 声明的证据引用中不属于当前 RUN 的编号；保留用于审计，不参与建单证据。
    invalid_evidence_refs: tuple[str, ...] = ()
    #: 证据引用全部失效时为不可比原因；部分失效时仅留痕不冒充有效引用。
    evidence_issue: str | None = None
    #: 样本计数矛盾（有效数超过总数等）时保留的明确原因。
    sample_issue: str | None = None
    #: 可选受控语料漂移序列声明（provenance.comparison_series 解析结果）；未声明为 None。
    comparison_series: ComparisonSeries | None = None
    #: 显式声明非法时的原因；合法或未声明时为 None。
    comparison_series_issue: str | None = None
    #: 目标系统与适配器快照；受控序列键据此继续严格校验 target/adapter。
    target_id: str | None = None
    adapter_code: str | None = None
    #: 原始 run_metric 主键与 scopes[] 下标，供趋势报告定位原始证据。
    run_id: int | None = None
    scope_index: int | None = None

    @property
    def dataset_label(self) -> str:
        return "+".join(f"{code}@{self.dataset_versions.get(code, 'UNVERIFIED')}"
                        for code in self.datasets) or "UNVERIFIED"

    @property
    def comparison_series_authorized(self) -> bool:
        """声明合法且当前指标在 metric_ids 白名单内；否则继续严格比较。"""
        series = self.comparison_series
        return (series is not None and self.comparison_series_issue is None
                and series.authorizes(self.metric_id))

    def _controlled_comparison_key(self) -> str | None:
        """受控序列键：仅当声明合法、指标获授权且原始 corpus/dataset 指纹齐全。"""
        series = self.comparison_series
        if (series is None or self.comparison_series_issue is not None
                or not series.authorizes(self.metric_id)):
            return None
        if not self.fingerprints or any(
            not stamp.get("corpus") or not stamp.get("dataset")
            for stamp in self.fingerprints.values()
        ):
            # 缺原始指纹时不得用 series 掩盖：退回严格键，且 comparison_issue 已拒绝。
            return None
        return _json([
            COMPARISON_SERIES_POLICY,
            series.series_id, series.policy, series.version, series.corpus_axis,
            list(series.effective_metric_ids),
            # 提案键之外显式纳入 target_id / adapter_code：load_shared_batch 已按
            # system + adapter 过滤，这里再在 SharedPoint 层保证不跨目标/适配器混序列。
            self.target_id, self.adapter_code,
            self.datasets, self.track, self.question_source,
            self.dataset_versions,
            {code: stamp["dataset"] for code, stamp in self.fingerprints.items()},
            self.metric_versions, self.unit,
            self.effective_target.comparison_key if self.effective_target else None,
        ])

    @property
    def comparison_key_kind(self) -> str:
        """``controlled_corpus_drift`` 表示本点使用受控序列键；``strict`` 为默认严格键。"""
        return "controlled_corpus_drift" if self._controlled_comparison_key() is not None else "strict"

    @property
    def comparison_key(self) -> str:
        controlled = self._controlled_comparison_key()
        if controlled is not None:
            return controlled
        # 默认/严格回退：与未引入 comparison_series 之前逐字节一致。
        return _json([self.datasets, self.track, self.question_source, self.dataset_versions,
                      self.fingerprints, self.metric_versions, self.unit,
                      self.effective_target.comparison_key if self.effective_target else None])

    def export(self) -> dict[str, Any]:
        row = asdict(self)
        for key in ("started_at", "computed_at"):
            stamp = row[key]
            row[key] = stamp.isoformat() if stamp is not None else None
        return row


@dataclass(frozen=True)
class SharedBatch:
    perception_input: PerceptionInput
    run_code: str
    points: tuple[SharedPoint, ...]


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # SQLite v1.3 also uses timestamps without an explicit offset; interpret as UTC.
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (AttributeError, ValueError, OverflowError):
        return None


def _week(stamp: datetime) -> date:
    day = stamp.date()
    return day - timedelta(days=day.weekday())


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (float, int) and isfinite(value) else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _target(
    rows: list[sqlite3.Row], started: datetime | None,
) -> tuple[EffectiveTarget | None, str | None]:
    if started is None:
        return None, "缺批次启动时刻，无法核验生效目标线"
    for specific in (True, False):
        active = []
        for row in rows:
            if (row["system_id"] is not None) != specific:
                continue
            start, end = _timestamp(row["effective_from"]), _timestamp(row["effective_to"])
            if start is None or (row["effective_to"] is not None and (end is None or end <= start)):
                return None, "目标线生效区间无效"
            if start <= started and (end is None or started < end):
                active.append(row)
        if len(active) > 1:
            return None, "同一优先级的生效目标线重叠"
        if active:
            row = active[0]
            value, tolerance = _number(row["target_value"]), _number(row["tolerance_pp"])
            relation = row["target_relation"]
            if value is None or tolerance is None or tolerance < 0 or relation not in ("gte", "lte", "eq"):
                return None, "目标线数值、方向或容差无效"
            return EffectiveTarget(value, relation, tolerance, "system" if specific else "global",
                                   row["effective_from"], row["effective_to"]), None
    return None, "批次启动时无生效目标线"


def _read_point(
    row: sqlite3.Row, scope: dict[str, Any], index: int, versions: dict[str, str | None],
    targets: list[sqlite3.Row], known_evidence: set[str], *, task_id: str | None,
    diagnostic_id: str | None, diagnostic_origin: bool,
    target_id: str | None = None, adapter_code: str | None = None,
) -> SharedPoint:
    started = _timestamp(row["started_at"])
    target, target_issue = _target(targets, started)
    lineage = _object(scope.get("provenance"))
    raw_datasets = scope.get("datasets")
    if isinstance(raw_datasets, list):
        # v1.3 写入侧有两种形状：字符串数组（旧）或对象数组（含 dataset_id 键，新）。
        # 读侧统一收敛为 dataset_code 字符串列表，避免对象数组被 _text 判空。
        dataset_codes = [
            _text(item) if isinstance(item, str)
            else _text(item.get("dataset_id")) if isinstance(item, dict)
            else None
            for item in raw_datasets
        ]
    else:
        dataset_codes = []
    datasets = tuple(sorted({code for code in dataset_codes if code is not None}))
    track, source, unit = (_text(scope.get(key)) for key in ("track", "question_source", "unit"))
    metric_run_id = _text(scope.get("metric_run_id"))
    scope_key = metric_run_id or _json(["unknown", index, datasets, track, source])
    stated = _object(lineage.get("dataset_versions"))
    point_versions = {code: version for code in datasets if (version := _text(versions.get(code)))}
    stamps = _object(lineage.get("fingerprints"))
    fingerprints = {code: {kind: _text(_object(stamps.get(code)).get(kind))
                           for kind in ("corpus", "dataset")} for code in datasets}
    series, series_issue = parse_comparison_series(lineage.get("comparison_series"))
    metric_versions = {key: value for key in ("probe_version", "scoring_version", "registry_version")
                       if (value := _text(lineage.get(key)))}
    comparison = []
    if not datasets or len(datasets) != len(dataset_codes) or not (track and source and metric_run_id and unit):
        comparison.append("分项范围、轨道、来源、单位或标识缺失")
    unknown = {"UNVERIFIED", "UNKNOWN", "NULL", "NONE", "N/A"}
    if any(code not in point_versions or point_versions[code].upper() in unknown or (
        code in stated and point_versions[code] != _text(stated[code])
    ) for code in datasets):
        comparison.append("题库版本缺失、存在歧义或与 run_dataset 不一致")
    if not all(value and value.upper() not in unknown
               for stamp in fingerprints.values() for value in stamp.values()):
        origin = _text(lineage.get("corpus_fingerprint_source"))
        comparison.append("缺语料或题集指纹" + (f"（{origin}）" if origin else ""))
    if series_issue:
        comparison.append(series_issue)
    elif series is not None and (not fingerprints or any(
            not stamp.get("corpus") or not stamp.get("dataset")
            for stamp in fingerprints.values())):
        comparison.append(
            "受控序列声明要求各数据集原始 corpus/dataset 指纹齐全，不能用 comparison_series 掩盖缺指纹"
        )
    if len(metric_versions) != 3:
        comparison.append("指标口径版本缺失")
    # A judge's scoring or prompt revision also changes the comparable cohort when supplied.
    if (lineage.get("judge_participation") is True or (_count(lineage.get("judge_calls")) or 0) > 0) and not (
        lineage.get("judge_versions") and lineage.get("prompt_versions")
    ):
        comparison.append("缺裁判或提示词版本")
    for key in ("judge_versions", "prompt_versions", "rule_versions"):
        if lineage.get(key):
            metric_versions[key] = _json(lineage[key])
    if target_issue:
        comparison.append(target_issue)
    declared_refs: list[str] = []
    invalid_shape = False
    for key in ("evidence_refs", "scoring_evidence_refs"):
        listed = scope.get(key)
        if isinstance(listed, list):
            for ref in listed:
                if isinstance(ref, str) and ref.strip():
                    declared_refs.append(ref)
                elif ref is not None:
                    invalid_shape = True
    valid_refs = tuple(dict.fromkeys(ref for ref in declared_refs if ref in known_evidence))
    invalid_refs = tuple(dict.fromkeys(ref for ref in declared_refs if ref not in known_evidence))
    evidence_issue = None
    if invalid_refs or invalid_shape:
        evidence_issue = (
            f"证据引用无效或不属于当前 RUN（{len(invalid_refs) + int(invalid_shape)} 条）"
        )
        if (declared_refs or invalid_shape) and not valid_refs:
            evidence_issue = f"证据引用全部失效（{len(invalid_refs) + int(invalid_shape)} 条）"
            comparison.append(evidence_issue)
    recorded_kind = _text(scope.get("record_kind"))
    source_status = _text(scope.get("status"))
    source_reason = _text(scope.get("reason"))
    qualification = _object(scope.get("qualification"))
    reportable = qualification.get("reportable")
    reportable = reportable if type(reportable) is bool else None
    qualification_reason = _text(qualification.get("reason"))
    presentation = _object(scope.get("presentation"))
    sample_eligible = presentation.get("eligible_by_sample_size")
    sample_eligible = sample_eligible if type(sample_eligible) is bool else None
    coverage_obj = _object(scope.get("coverage"))
    coverage_complete = coverage_obj.get("complete")
    coverage_complete = coverage_complete if type(coverage_complete) is bool else None
    value = _number(scope.get("value"))
    raw_sample = _object(scope.get("sample"))
    sample = {key: _count(raw_sample.get(key)) for key in (
        "valid_count", "total_count", "excluded_count", "scanned_count",
    )}
    sample_issue = None
    if sample["total_count"] is not None and (
        (sample["valid_count"] is not None and sample["valid_count"] > sample["total_count"])
        or (
            sample["valid_count"] is not None and sample["excluded_count"] is not None
            and sample["valid_count"] + sample["excluded_count"] > sample["total_count"]
        )
    ):
        sample_issue = "样本计数矛盾：有效样本数超过总数或有效数与排除数之和超过总数"
    interval = _object(scope.get("confidence_interval"))
    low, high = _number(interval.get("lower")), _number(interval.get("upper"))
    status, reason = "MEASURABLE", source_reason
    if source_status == "na":
        status, reason = "N_A", source_reason or "上游结果不可测"
    elif source_status == "failed":
        status, reason = "FAILED", source_reason or "上游结果失败"
    elif recorded_kind != "formal" or source_status not in ("green", "yellow", "red"):
        status, reason = "UNCERTAIN", source_reason or f"不能用于正式判断（{recorded_kind}/{source_status}）"
    elif diagnostic_origin or (_text(lineage.get("material_origin")) or "").startswith("synthetic"):
        status, reason = "UNCERTAIN", "诊断批或合成材料不参与正式判断"
    elif coverage_complete is False:
        status, reason = "NOT_READY", "分项覆盖不完整，不能用于正式判断"
    elif reportable is False:
        detail = f"：{qualification_reason}" if qualification_reason else ""
        status, reason = "UNCERTAIN", f"上游标注不可报告{detail}"
    elif sample_eligible is False:
        status, reason = "UNCERTAIN", "样本量不满足上游出灯资格"
    elif sample_issue:
        status, reason = "NOT_READY", sample_issue
    elif row["level"] == "T0" and (
        row["llm_call_count"] != 0 or row["judge_calls"] != 0
        or lineage.get("judge_calls", 0) != 0 or lineage.get("judge_participation") is True
    ):
        status, reason = "UNCERTAIN", "T0 批次存在裁判调用或调用计数异常"
    elif row["run_status"] == "partial" and _object(scope.get("coverage")).get("complete") is not True:
        status, reason = "NOT_READY", "部分完成批次缺少该分项覆盖完整的依据"
    elif (row["run_status"] not in ("completed", "partial") or started is None
          or (finished := _timestamp(row["finished_at"])) is None or finished < started):
        status, reason = "NOT_READY", "评测未结束或批次时间无效"
    elif (value is None or sample["valid_count"] is None or low is None or high is None or low > high
          or (unit in ("ratio", "auc") and not (0 <= value <= 1 and 0 <= low <= high <= 1))):
        status, reason = "NOT_READY", "点估计、有效样本量或置信区间无效"
    return SharedPoint(
        row["run_code"], task_id, diagnostic_id, diagnostic_origin, started,
        _timestamp(row["computed_at"]), row["metric_code"], metric_run_id,
        scope_key, datasets, point_versions, track, source, unit, recorded_kind, source_status,
        source_reason, status, reason, value, sample, (low, high), metric_versions, fingerprints,
        target, "；".join(comparison) or None, valid_refs,
        _text(lineage.get("corpus_fingerprint_source")),
        reportable, qualification_reason, sample_eligible, coverage_complete,
        invalid_refs, evidence_issue, sample_issue,
        series, series_issue, target_id, adapter_code, row["run_id"], index,
    )


def _point_fingerprints(point: SharedPoint) -> dict[str, Any]:
    """Preserve each dataset in a combined scope. Never pick a representative."""
    if not point.fingerprints or not all(all(v.values()) for v in point.fingerprints.values()):
        return {}
    if len(point.fingerprints) == 1:
        return dict(next(iter(point.fingerprints.values())))
    return {kind: {code: stamp[kind] for code, stamp in point.fingerprints.items()}
            for kind in ("corpus", "dataset")}


def _series(anchor: SharedPoint, history: list[SharedPoint], window: int, target_id: str) -> MetricSample:
    # Keep the explicit anchor for its week. Multiple potential baselines in another week
    # are ambiguous; missing weeks break continuity. Neither case creates a synthetic metric.
    picked = [anchor]
    by_week: dict[date, list[SharedPoint]] = defaultdict(list)
    for point in history:
        # Action/retest is not a baseline candidate, even when its metric payload is measurable.
        if point.started_at is not None and not point.diagnostic_origin:
            by_week[_week(point.started_at)].append(point)
    if anchor.started_at is not None:
        start = _week(anchor.started_at)
        for offset in range(1, window):
            candidates = by_week.get(start - timedelta(weeks=offset), [])
            if not candidates:
                break
            point = candidates[0]
            if len(candidates) > 1:
                # Retain the ambiguous week as unavailable, not as a selected baseline.
                point = replace(point, comparison_issue="同一历史周有多个候选分项，未选定基线",
                                value=None, status="NOT_READY", reason="历史周基线不唯一",
                                sample={key: None for key in point.sample}, ci=(None, None),
                                evidence_refs=())
            picked.append(point)
    selected = tuple(reversed(picked))
    return MetricSample(
        metric_id=anchor.metric_id, dataset_version=anchor.dataset_label, scope_key=anchor.scope_key,
        target_id=target_id, metric_version=anchor.metric_versions.get("scoring_version"),
        periods=tuple(_week(p.started_at).isoformat() if p.started_at else "UNVERIFIED" for p in selected),
        values=tuple(p.value for p in selected),
        sample_sizes=tuple(p.sample["valid_count"] for p in selected),
        point_dataset_versions=tuple(p.dataset_label for p in selected),
        point_metric_versions=tuple(p.metric_versions.get("scoring_version") for p in selected),
        result_statuses=tuple(p.status for p in selected), status_reasons=tuple(p.reason for p in selected),
        batch_ids=tuple(p.run_code for p in selected), point_computed_ats=tuple(p.computed_at for p in selected),
        point_ci_lowers=tuple(p.ci[0] if p.ci[0] is None or p.ci[1] is None or p.ci[0] <= p.ci[1]
                              else None for p in selected),
        point_ci_uppers=tuple(p.ci[1] if p.ci[0] is None or p.ci[1] is None or p.ci[0] <= p.ci[1]
                              else None for p in selected),
        point_comparison_issues=tuple(p.comparison_issue for p in selected),
        point_fingerprints=tuple(_point_fingerprints(p) for p in selected),
        point_comparison_keys=tuple(p.comparison_key for p in selected),
        point_comparison_series=tuple(
            p.comparison_series.as_dict()
            if p.comparison_series is not None and p.comparison_series_issue is None else None
            for p in selected
        ),
        point_evidence_refs=tuple(p.evidence_refs for p in selected),
        point_targets=tuple(
            {
                "value": p.effective_target.value,
                "relation": p.effective_target.relation,
                "tolerance_pp": p.effective_target.tolerance_pp,
                "source": p.effective_target.source,
                "effective_from": p.effective_target.effective_from,
                "effective_to": p.effective_target.effective_to,
            } if p.effective_target is not None else None
            for p in selected
        ),
        point_record_kinds=tuple(p.record_kind for p in selected),
        point_source_statuses=tuple(p.source_status for p in selected),
        point_reportable=tuple(p.reportable for p in selected),
        point_qualification_reasons=tuple(p.qualification_reason for p in selected),
        point_sample_eligible=tuple(p.sample_eligible for p in selected),
        point_coverage_complete=tuple(p.coverage_complete for p in selected),
        point_invalid_evidence_refs=tuple(p.invalid_evidence_refs for p in selected),
        point_evidence_issues=tuple(p.evidence_issue for p in selected),
        evidence_refs=tuple(dict.fromkeys(ref for p in selected for ref in p.evidence_refs)), is_mock=False,
    )


def load_shared_batch(path: Path, run_code: str, ruleset: RuleSet) -> SharedBatch:
    """Read a consistent snapshot of the anchor and earlier weeks for the same system."""
    try:
        with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            return _load(db, run_code, ruleset)
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        raise ConfigError("无法按 v1.3 契约读取共享库或分项数据",
                          error_code="SHARED_READ_INVALID") from exc


def _has_operator(db: sqlite3.Connection) -> bool:
    """v1.2 起 ``run`` 有 operator；极简测试夹具可能没有该列。"""
    return any(row[1] == "operator" for row in db.execute("PRAGMA table_info(run)"))


def _load(db: sqlite3.Connection, run_code: str, ruleset: RuleSet) -> SharedBatch:
    has_operator = _has_operator(db)
    operator = ", r.operator" if has_operator else ""
    anchor = db.execute(f"""
        SELECT r.id, r.started_at{operator}, s.id system_id, s.system_code, r.adapter_code_snapshot
        FROM run r JOIN adapter a ON a.id = r.adapter_id JOIN system s ON s.id = a.system_id
        WHERE r.run_code = ? AND r.adapter_code_snapshot = a.adapter_code
    """, (run_code,)).fetchone()
    if anchor is None:
        raise ConfigError("共享库找不到该批次或无法核验被测系统", error_code="SHARED_RUN_UNKNOWN")
    if has_operator and anchor["operator"] in _MOCK_OPERATORS:
        # 演示/离线批次不能作为正式趋势锚点，避免本地联调数据被当成生产水位。
        raise ConfigError("共享库批次为模拟或离线运行，不能用于正式趋势",
                          error_code="SHARED_RUN_MOCK")
    target_id = anchor["system_code"]
    adapter_code = anchor["adapter_code_snapshot"]
    anchor_time = _timestamp(anchor["started_at"])
    target_rows: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in db.execute("SELECT * FROM metric_target WHERE system_id = ? OR system_id IS NULL",
                          (anchor["system_id"],)):
        target_rows[row["metric_code"]].append(row)

    windows = {metric: max(rule.window_periods for rule in ruleset.active_for(metric))
               for rule in ruleset.rules if rule.enabled for metric in rule.applies_to.metric_ids}
    max_window = max(windows.values(), default=1)
    earliest = _week(anchor_time) - timedelta(weeks=max_window - 1) if anchor_time else None
    rows = db.execute(f"""
        SELECT r.id run_id, r.run_code, r.started_at, r.finished_at, r.status run_status{operator},
               r.level, r.llm_call_count, m.metric_code, m.computed_at, m.caliber_json,
               m.judge_calls,
               EXISTS (SELECT 1 FROM event e WHERE e.verification_run_id = r.id) AS is_retest
        FROM run r JOIN adapter a ON a.id = r.adapter_id JOIN run_metric m ON m.run_id = r.id
        WHERE a.system_id = ? AND r.adapter_code_snapshot = ? AND a.adapter_code = r.adapter_code_snapshot
          AND (r.id = ? OR (julianday(r.started_at) >= julianday(?)
                           AND julianday(r.started_at) < julianday(?)))
        ORDER BY julianday(r.started_at), r.id, m.metric_code
    """, (anchor["system_id"], anchor["adapter_code_snapshot"], anchor["id"],
          earliest.isoformat() if earliest else None, anchor_time.isoformat() if anchor_time else None))
    versions: dict[int, dict[str, str | None]] = {}
    evidence: dict[int, set[str]] = {}
    all_points: list[SharedPoint] = []
    by_scope: dict[tuple[str, str], list[SharedPoint]] = defaultdict(list)
    for row in rows:
        run_id = row["run_id"]
        if has_operator and row["operator"] in _MOCK_OPERATORS:
            # 同一窗口内的历史模拟批次也不参与基线选择。
            continue
        if run_id not in versions:
            snapshot: dict[str, str | None] = {}
            for dataset, version in db.execute(
                "SELECT dataset_code, dataset_version FROM run_dataset WHERE run_id = ?", (run_id,),
            ):
                snapshot[dataset] = version if dataset not in snapshot else None
            versions[run_id] = snapshot
            evidence[run_id] = {ref for (ref,) in db.execute(
                "SELECT evidence_code FROM evidence WHERE related_run_id = ?", (run_id,),
            )}
        payload = json.loads(row["caliber_json"])
        scopes = _object(payload).get("scopes")
        if not isinstance(scopes, list) or not scopes or any(not isinstance(s, dict) for s in scopes):
            raise ConfigError("共享库指标缺少有效的 caliber_json.scopes", error_code="SHARED_SCOPES_INVALID")
        for i, scope in enumerate(scopes):
            diagnostic_id = _text(scope.get("diagnostic_id")) or _text(payload.get("diagnostic_id"))
            point = _read_point(
                row, scope, i, versions[run_id], target_rows[row["metric_code"]], evidence[run_id],
                task_id=_text(payload.get("task_id")), diagnostic_id=diagnostic_id,
                diagnostic_origin=bool(diagnostic_id or row["is_retest"]),
                target_id=target_id, adapter_code=adapter_code,
            )
            all_points.append(point)
            by_scope[(point.metric_id, point.scope_key)].append(point)
    samples = []
    for (metric, _), points in by_scope.items():
        latest = [point for point in points if point.run_code == run_code]
        if not latest:
            continue
        original = latest[0]
        if len(latest) != 1:
            original = replace(original, comparison_issue="原批次存在重复的分项范围，不能判定")
        samples.append(_series(original, [p for p in points if p.run_code != run_code],
                               windows.get(metric, 1), target_id))
    return SharedBatch(PerceptionInput(target_id, tuple(samples), TriggerType.METRIC_DROP, False),
                       run_code, tuple(all_points))
