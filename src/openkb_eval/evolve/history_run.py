"""将 bhtbk RUN 或指标组批次归档转换为既有感知输入。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel, TriggerType
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.rules import MetricSample, RuleSet
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage


# bhtbk 扩展执行器的历史编号及标题。新版汇总召回采用 QA-D7，历史 M1-04 不在此表。
_BHTBK_RETRIEVAL = {
    ("M1-01", "同域检索 recall@5"): ("recall_in_domain", "QA-D1"),
    ("M1-02", "跨域检索 recall@5"): ("recall_cross_domain", "QA-D2"),
    ("M1-03", "多跳检索 recall@K"): ("recall_multi_hop", "QA-D3"),
    ("M1-05", "排序质量 nDCG@10"): ("ndcg", "QA-D1"),
}


@dataclass(frozen=True)
class RunMetric:
    metric_id: str
    dataset_id: str
    dataset_version: str
    source_code: str
    source_name: str
    source_status: str
    status: str
    value: float | None
    sample_size: int
    reason: str | None
    ci_lower: float | None
    ci_upper: float | None
    evidence_ref: str
    comparison_profile: dict[str, Any]
    computed_at: str | None = None


@dataclass(frozen=True)
class HistoryRun:
    run_id: str
    target_id: str
    source: str
    file_name: str
    file_sha256: str
    source_time: str
    period: str
    timestamp_has_offset: bool
    is_mock: bool
    metrics: tuple[RunMetric, ...]
    unmapped_metrics: tuple[dict[str, str], ...] = ()


def _invalid(message: str) -> ConfigError:
    return ConfigError(message, error_code="HISTORY_RUN_INVALID")


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(f"{field} 必须是对象")
    return value


def _rows(value: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise _invalid(f"{field} 必须是数组")
    return [_object(row, field) for row in value]


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise _invalid(f"{field} 需要规范的非空文本")
    return value


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()


def _interval(value: Any, lower: str, upper: str) -> tuple[float | None, float | None]:
    if value is None:
        return None, None
    interval = _object(value, "置信区间")
    return interval.get(lower), interval.get(upper)


def _bhtbk_metrics(data: dict[str, Any], source_ref: str) -> tuple[list[RunMetric], list[dict[str, str]]]:
    kb = _object(data.get("kb"), "kb")
    dataset = _object(data.get("dataset"), "dataset")
    fingerprint = _text(dataset.get("sha256"), "dataset.sha256").lower()
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        raise _invalid("dataset.sha256 不是整批数据的 SHA-256")
    counts = _object(dataset.get("by_type"), "dataset.by_type")
    system = _object(data.get("system"), "system")
    versions = _object(data.get("versions"), "versions")
    profile = {
        "source": "bhtbk.metrics.extended",
        "engine": _text(system.get("engine"), "system.engine"),
        "adapter": _text(system.get("adapter"), "system.adapter"),
        "retriever": _text(system.get("retriever"), "system.retriever"),
        "embedding": versions.get("embed_model"),
        "embedding_dim": versions.get("dim"),
        "chunk_size": versions.get("chunk_size"),
        "probe_version": versions.get("probe_version"),
        "kb_docs": kb.get("n_docs"),
        "kb_chunks": kb.get("n_chunks"),
        "vectors_ready": kb.get("vectors_ready"),
        "retrieval_limit": system.get("top_k_retrieval"),
    }
    if profile["engine"] != "metrics.extended":
        raise _invalid("历史编号映射需要 bhtbk 的 metrics.extended 来源")
    k_map = _object(system.get("k_map"), "system.k_map")
    points = []
    unmapped = []
    for index, row in enumerate(_rows(data.get("metrics"), "metrics")):
        code = _text(row.get("mid"), "metrics.mid")
        name = _text(row.get("name"), "metrics.name")
        ref = f"{source_ref}#/metrics/{index}"
        mapping = _BHTBK_RETRIEVAL.get((code, name))
        if mapping is None or mapping[1] not in counts:
            unmapped.append({
                "source_code": code, "name": name, "evidence_ref": ref,
                "reason": (
                    "历史汇总召回使用 QA-D1，现行汇总召回使用 QA-D7"
                    if code == "M1-04" and name == "汇总检索 recall@K"
                    else "当前回放范围缺少已核对的指标口径或题库来源"
                ),
            })
            continue
        metric_id, dataset_id = mapping
        lower, upper = _interval(row.get("ci"), "low", "high")
        value, reason = row.get("value"), row.get("na_reason")
        if reason and value is not None:
            raise _invalid(f"{code} 同时含指标值和不可测原因")
        if value is not None:
            status = "MEASURABLE"
            reason = row.get("light_reason")
        elif reason:
            status = "N_A"
        else:
            status, reason = "NOT_READY", "历史 RUN 缺少结果值"
        count = row.get("n")
        if type(count) is not int or type(counts[dataset_id]) is not int or not 0 <= count <= counts[dataset_id]:
            raise _invalid(f"{code} 的有效样本量与题库范围不符")
        points.append(RunMetric(
            metric_id, dataset_id, f"sha256:{fingerprint}", code, name,
            _text(row.get("light"), "metrics.light"), status, value, count, reason,
            lower, upper, ref,
            {**profile, "dataset_id": dataset_id, "k": 10 if metric_id == "ndcg" else k_map.get(dataset_id)},
        ))
    return points, unmapped


def _metric_batch(
    data: dict[str, Any], scope: dict[str, Any], source_ref: str,
) -> tuple[list[RunMetric], bool]:
    points = []
    is_mock = False
    execution_context = _object(data.get("execution_context", {}), "execution_context")
    identity = {key: _text(scope.get(key), f"scope.{key}") for key in ("task_id", "adapter_id", "tested_system")}
    for index, row in enumerate(_rows(data.get("results"), "results")):
        if (
            any(row.get(key) != expected for key, expected in identity.items())
            or "batch_id" in row and row["batch_id"] != data["batch_id"]
        ):
            raise _invalid("指标结果与归档的批次、任务、适配器或目标不一致")
        metric_id = _text(row.get("metric_id"), "results.metric_id")
        provenance = _object(row.get("provenance"), "results.provenance")
        datasets = _object(provenance.get("dataset_versions"), "dataset_versions")
        if len(datasets) != 1:
            raise _invalid("当前感知输入要求每个指标结果对应一个明确题库")
        dataset_id, version = next(iter(datasets.items()))
        version = _text(version, "dataset_version")
        if version.lower() in {"latest", "*"}:
            raise _invalid("历史批次须使用确切题库版本")
        source_status = _text(row.get("status"), "results.status")
        qualification = _object(row.get("qualification"), "results.qualification")
        material = provenance.get("material_origin")
        synthetic = isinstance(material, str) and material.startswith("synthetic")
        is_mock |= synthetic
        reason = qualification.get("reason") or row.get("reason")
        value = row.get("value")
        if source_status in ("failed", "na"):
            status = {"failed": "FAILED", "na": "N_A"}[source_status]
            reason = _text(row.get("reason") or reason, "不可用结果原因")
        elif (
            qualification.get("reportable") is True and not synthetic
            and row.get("record_kind", "formal") == "formal"
            and all(record.get("diagnostic_id") is None for record in (data, scope, row))
        ):
            status = "MEASURABLE"
        else:
            status = "NOT_READY"
            reason = reason or "批次只有诊断结果，尚无正式趋势资格"
        lower, upper = _interval(row.get("confidence_interval"), "lower", "upper")
        points.append(RunMetric(
            metric_id, _text(dataset_id, "dataset_id"), version, metric_id,
            _text(row.get("name"), "results.name"), source_status,
            status, value, _object(row.get("sample"), "results.sample").get("valid_count"),
            reason, lower, upper, f"{source_ref}#/results/{index}",
            {
                "source": "metric-run-batch", "adapter": identity["adapter_id"],
                "dataset_id": dataset_id, "scoring_version": provenance.get("scoring_version"),
                "registry_version": provenance.get("registry_version"),
                "probe_version": provenance.get("probe_version"),
                "unit": row.get("unit"),
                "material_origin": material, "execution_context": execution_context,
                "fingerprints": provenance.get("fingerprints") or {},
            },
        ))
    return points, is_mock


def read_history_run(path: str | Path) -> HistoryRun:
    """读取归档原始字节并保留定位。无时区的历史时间只用于同类记录排序。"""
    path = Path(path)
    try:
        raw = path.read_bytes()
        data = _object(json.loads(raw), "RUN")
    except (OSError, ValueError) as exc:
        raise _invalid(f"无法读取 RUN 文件 {path.name}") from exc
    digest = sha256(raw).hexdigest()
    source_ref = f"sha256:{digest}"
    if "run_id" in data and "metrics" in data:
        run_id = _text(data["run_id"], "run_id")
        target = _text(_object(data.get("kb"), "kb").get("name"), "kb.name")
        source_time = _text(data.get("created_at"), "created_at")
        points, unmapped = _bhtbk_metrics(data, source_ref)
        source, is_mock = "bhtbk", False
    elif "batch_id" in data and "results" in data:
        scope = _object(data.get("scope"), "scope")
        run_id = _text(data["batch_id"], "batch_id")
        target = _text(scope.get("tested_system"), "scope.tested_system")
        source_time = _text(data.get("finished_at"), "finished_at")
        points, is_mock = _metric_batch(data, scope, source_ref)
        source, unmapped = "metric-run-batch", []
    else:
        raise _invalid(f"{path.name} 不是支持的 RUN 或 Metric 批次归档")
    try:
        parsed = datetime.fromisoformat(source_time.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _invalid(f"{path.name} 的归档时间格式无效") from exc
    has_offset = parsed.utcoffset() is not None
    period = parsed.astimezone(timezone.utc).isoformat() if has_offset else parsed.isoformat()
    return HistoryRun(
        run_id, target, source, path.name, digest, source_time, period, has_offset,
        is_mock, tuple(points), tuple(unmapped),
    )


def adapt_run_history(
    runs: Sequence[HistoryRun], *, metric_ids: Sequence[str] = (),
) -> PerceptionInput:
    """按一个明确目标归并趋势点，沿用感知已有的版本一致性校验。"""
    if not runs or len({run.target_id for run in runs}) != 1:
        raise _invalid("历史窗口需要同一目标的 RUN")
    if len({run.run_id for run in runs}) != len(runs):
        raise _invalid("历史窗口中有重复的 RUN 标识")
    if len({run.timestamp_has_offset for run in runs}) != 1:
        raise _invalid("历史窗口混入了不同时间基准的 RUN")
    selected = set(metric_ids)
    groups: dict[tuple[str, str, str], list[tuple[HistoryRun, RunMetric]]] = {}
    for run in runs:
        for point in run.metrics:
            if not selected or point.metric_id in selected:
                key = (point.metric_id, point.dataset_id, point.dataset_version)
                groups.setdefault(key, []).append((run, point))
    if missing := selected - {metric_id for metric_id, _, _ in groups}:
        raise _invalid("RUN 没有可映射的指标 " + "、".join(sorted(missing)))
    samples = []
    for (metric_id, dataset_id, dataset_version), series in groups.items():
        series.sort(key=lambda pair: pair[1].computed_at or pair[0].period)
        # 此版本键仅用于趋势上下文一致性，原题库指纹及源版本在归档证据中独立保留。
        keys = tuple(f"profile-sha256:{_digest(point.comparison_profile)}" for _, point in series)
        sample = MetricSample(
            metric_id=metric_id, target_id=runs[0].target_id, dataset_version=dataset_version,
            scope_key=dataset_id, point_comparison_keys=keys,
            periods=tuple(point.computed_at or run.period for run, point in series),
            point_computed_ats=tuple(
                datetime.fromisoformat(point.computed_at) if point.computed_at else None
                for _, point in series
            ) if any(point.computed_at for _, point in series) else (),
            values=tuple(point.value for _, point in series),
            sample_sizes=tuple(point.sample_size for _, point in series),
            metric_version=keys[-1], point_metric_versions=keys,
            point_dataset_versions=tuple(point.dataset_version for _, point in series),
            result_statuses=tuple(point.status for _, point in series),
            batch_ids=tuple(run.run_id for run, _ in series),
            status_reasons=tuple(point.reason for _, point in series),
            point_ci_lowers=tuple(point.ci_lower for _, point in series),
            point_ci_uppers=tuple(point.ci_upper for _, point in series),
            evidence_refs=tuple(point.evidence_ref for _, point in series),
            # 与 shared_input 同口径：逐期指纹只透传，安全类指标缺指纹时判不可比。
            point_fingerprints=tuple(
                point.comparison_profile.get("fingerprints") or {} for _, point in series
            ),
            is_mock=any(run.is_mock for run, _ in series),
        )
        sample.validate()
        samples.append(sample)
    return PerceptionInput(
        target_id=runs[0].target_id, metric_samples=tuple(samples),
        trigger_type=TriggerType.METRIC_DROP, is_mock=any(sample.is_mock for sample in samples),
    )


def replay_run_history(
    runs: Sequence[HistoryRun], ruleset: RuleSet, *, metric_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """运行感知阶段并输出可追溯的本地回放结果。"""
    inputs = adapt_run_history(runs, metric_ids=metric_ids)
    ctx = RunContext(
        run_id="history-replay:" + _digest(sorted(run.file_sha256 for run in runs)),
        target_id=inputs.target_id, trigger_level=TriggerLevel.T2, trigger_source="history_replay",
        trigger_time=utcnow(), budget=BudgetLedger(), is_mock=True,
    )
    stage = PerceptionStage(ruleset, inputs).run(ctx)
    assert ctx.perception is not None
    return {
        "scope": "offline_history_replay",
        "target_id": inputs.target_id,
        "input_is_mock": inputs.is_mock,
        "rules_is_example": ruleset.is_example,
        "archive_runs": [asdict(run) for run in runs],
        "metric_samples": [asdict(sample) for sample in inputs.metric_samples],
        "perception": ctx.perception.model_dump(mode="json"),
        "terminal_state": stage.terminal_state.value if stage.terminal_state is not None else None,
    }
