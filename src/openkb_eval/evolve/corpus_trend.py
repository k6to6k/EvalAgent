"""P0-13 语料增长趋势（四期）读取、可比性校验、逐期窗口与候选规则预览。

本模块只读共享库、不建单、不启动规划/归因/执行、不调用 LLM/Probe、不写远端：

- ``comparison_series`` 只在显式调用 :func:`prepare_validation_copy` 时写入隔离副本，
  属本地验证补充声明，绝不写原始共享库；原始分数、语料/题集指纹、目标线不改；
- 趋势数字全部来自真实 ``run_metric.caliber_json.scopes[]``（经 ``shared_input``
  解析并经 ``PerceptionStage`` 的可比性检查/候选规则求值），不手填；
- 百分点差一律用未舍入原始比率差 ×100 计算，只在显示时按 2 位 HALF_UP 舍入；
- 候选规则仅以 ``preview=True`` 加载，``review_pending`` 时只预览、不落 Incident。

A 侧可消费字段见 ``docs/corpus_growth_trend_contract.md``；真实四期预览见
``docs/corpus_growth_trend_report.md`` / ``.json`` / ``web/corpus_trend.html``。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date as date_cls, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Sequence

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.context import BudgetLedger, RunContext, utcnow
from openkb_eval.evolve.rules import DegradationRule, RuleSet, load_ruleset
from openkb_eval.evolve.shared_input import (
    COMPARISON_SERIES_ALLOWED_METRICS,
    COMPARISON_SERIES_AXES,
    COMPARISON_SERIES_POLICY,
    COMPARISON_SERIES_VERSION,
    SharedPoint,
    load_shared_batch,
    parse_comparison_series,
)
from openkb_eval.evolve.stages.perception import PerceptionInput, PerceptionStage

#: 报告结构版本；A 侧按该字段选择解析器。
TREND_SCHEMA = "openkb.corpus_growth_trend.v1"
#: 四期真实数据默认使用的受控序列（仅为本地验证补充声明；非评测侧正式写入）。
DEFAULT_SERIES_ID = "fastgpt-local-growth-202610"
DEFAULT_CORPUS_AXIS = "snapshot_version"
#: 四期三指标：同域、跨域、多跳。窗口期数不硬编码，来自候选规则 window.periods。
DEFAULT_METRICS: tuple[str, ...] = (
    "recall_in_domain", "recall_cross_domain", "recall_multi_hop",
)
#: 仅作严格对照、不进入趋势结论的指标（未列入授权白名单且缺目标线）。
DEFAULT_WATCH_METRICS: tuple[str, ...] = ("ndcg", "recall_summary")

METRIC_LABELS = {
    "recall_in_domain": "同域召回",
    "recall_cross_domain": "跨域召回",
    "recall_multi_hop": "多跳召回",
    "ndcg": "NDCG",
    "recall_summary": "摘要召回",
}
METRIC_ROLES = {
    "recall_in_domain": "same_domain",
    "recall_cross_domain": "cross_domain",
    "recall_multi_hop": "multi_hop",
}

#: 逐期窗口状态：四个必选主状态 + 数据/资格类阻断。
STATE_LABELS = {
    "candidate_matched": "候选规则命中",
    "incomparable": "不可比",
    "not_matched": "可比未命中",
    "window_insufficient": "窗口不足",
    "insufficient_sample": "样本不足",
    "result_not_ready": "结果未就绪",
    "missing": "缺数据/缺测",
    "rule_config_error": "规则配置错误",
}
STATE_PRIORITY = (
    "candidate_matched", "incomparable", "rule_config_error", "missing",
    "insufficient_sample", "window_insufficient", "result_not_ready", "not_matched",
)
_RULE_STATUS_TO_STATE = {
    "MATCHED": "candidate_matched",
    "NOT_MATCHED": "not_matched",
    "INSUFFICIENT_BASELINE": "window_insufficient",
    "INSUFFICIENT_SAMPLE": "insufficient_sample",
    "COMPARISON_INVALID": "incomparable",
    "RESULT_NOT_READY": "result_not_ready",
    "EVALUATION_ERROR": "rule_config_error",
}
_ISSUE_STATUS_TO_STATE = {
    "COMPARISON_INVALID": "incomparable",
    "RESULT_NOT_READY": "result_not_ready",
    "INSUFFICIENT_SAMPLE": "insufficient_sample",
    "RULE_CONFIG_ERROR": "rule_config_error",
    "INPUT_INVALID": "rule_config_error",
}
TREND_LABELS = {
    "down": "下降",
    "up": "上升",
    "flat": "持平",
    "rebound": "回升",
    "volatile": "波动",
    "insufficient": "数据不足",
    "missing": "缺数据",
}
ROUNDING_POLICY = {
    "delta_pp": (
        "百分点差 = (未舍入原始比率 current - base) × 100；使用 Decimal(str(raw)) 精确求差，"
        "仅在显示/数值字段按 ROUND_HALF_UP 保留 2 位；不先对原始比率舍入。"
    ),
    "value_display": "原始比值显示保留 4 位 ROUND_HALF_UP；报告同时保留 value 原始 float。",
    "raw_fields": "value / ci.lower / ci.upper / delta_*_unrounded 为未经显示舍入的原始值。",
    "rule_threshold": "阈值比较沿用 rules.py：weekly_down_by_pp 用 Decimal(str(raw)) 求累计降幅，门槛来自规则 YAML。",
}


class TrendInputError(ValueError):
    """趋势预览输入、声明或隔离副本不满足前置条件。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _round_decimal(value: Decimal, places: int) -> Decimal:
    quantum = Decimal(1).scaleb(-places)
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    return Decimal(0).quantize(quantum) if rounded == 0 else rounded


def _fmt_decimal(value: Decimal, places: int, suffix: str = "") -> str:
    return f"{_round_decimal(value, places):.{places}f}{suffix}"


def _value_display(value: float | None, places: int = 4) -> str | None:
    return None if value is None else _fmt_decimal(Decimal(str(value)), places)


def _pp_delta(current: float | None, base: float | None) -> dict[str, Any]:
    """百分点差：未舍入原始比率差 ×100；显示/数值字段最后按 2 位 HALF_UP 舍入。"""
    if current is None or base is None:
        return {"pp_raw": None, "pp": None, "display": None, "unrounded": None}
    raw = (Decimal(str(current)) - Decimal(str(base))) * Decimal(100)
    rounded = _round_decimal(raw, 2)
    return {
        "pp_raw": float(raw),
        "pp": float(rounded),
        "display": _fmt_decimal(rounded, 2, "pp"),
        "unrounded": format(raw, "f"),
    }


def _parse_ts(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _utc_text(stamp: datetime | None) -> str | None:
    return stamp.astimezone(timezone.utc).isoformat() if stamp is not None else None


def _single_corpus(point: SharedPoint) -> str | None:
    values = [stamp.get("corpus") for stamp in point.fingerprints.values()]
    values = [value for value in values if value]
    return values[0] if len(values) == 1 else None


def _target_display(target: Any) -> str | None:
    if target is None:
        return None
    symbols = {"gte": "≥", "lte": "≤", "eq": "="}
    text = f"{symbols.get(target.relation, target.relation)} {_fmt_decimal(Decimal(str(target.value)), 2)}"
    if target.tolerance_pp:
        text += f"（容差 {target.tolerance_pp:g}pp）"
    return text


def _classify_trend(values: Sequence[float | None]) -> dict[str, Any]:
    """由真实原始值派生趋势；支持下降/上升/持平/回升/波动/数据不足，不预设方向。"""
    usable = [float(value) for value in values if value is not None]
    if len(usable) < 2:
        return {
            "code": "insufficient" if usable else "missing",
            "label": TREND_LABELS["insufficient" if usable else "missing"],
            "directions": [],
            "deltas_pp": [],
            "latest_delta_pp": None,
            "basis": f"可用原始值 {len(usable)} 个，至少需要 2 个才能判定方向",
        }
    deltas = [
        (Decimal(str(right)) - Decimal(str(left))) * Decimal(100)
        for left, right in zip(usable, usable[1:])
    ]
    epsilon = Decimal("1e-9")
    directions = ["up" if delta > epsilon else "down" if delta < -epsilon else "flat" for delta in deltas]
    last, prior = directions[-1], directions[:-1]
    if last == "flat":
        code = "flat"
    elif last == "up":
        if "down" in prior and "up" not in prior:
            code = "rebound"
        elif "up" in prior and "down" in prior:
            code = "volatile"
        else:
            code = "up"
    else:
        code = "volatile" if "up" in prior else "down"
    arrow = {"up": "升", "down": "降", "flat": "平"}
    latest = _round_decimal(deltas[-1], 2)
    return {
        "code": code,
        "label": TREND_LABELS[code],
        "directions": directions,
        "deltas_pp": [float(_round_decimal(delta, 2)) for delta in deltas],
        "latest_delta_pp": float(latest),
        "latest_delta_pp_display": _fmt_decimal(latest, 2, "pp"),
        "basis": (
            f"按原始比率逐期方向判定：{'/'.join(arrow[d] for d in directions)}；"
            f"最新一期方向为{arrow[last]}（{_fmt_decimal(latest, 2, 'pp')}）"
        ),
    }


# ---------------------------------------------------------------------------
# manifest 与锚点
# ---------------------------------------------------------------------------

def load_manifest(path: str | Path) -> dict[str, Any]:
    """读取 simulation_manifest.json；不修改文件。"""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise TrendInputError(f"找不到 manifest: {manifest_path}")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TrendInputError(f"manifest 无法读取或不是合法 JSON: {manifest_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise TrendInputError("manifest 根节点必须为对象")
    manifest_stages(payload)
    return payload


def manifest_stages(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """校验并规范化四期阶段清单；阶段号/模拟周必须严格递增，防止时间顺序错排。"""
    raw_stages = manifest.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        raise TrendInputError("manifest.stages 必须为非空列表")
    stages: list[dict[str, Any]] = []
    seen_batches: set[str] = set()
    last_stage: int | None = None
    last_week: date_cls | None = None
    for index, raw in enumerate(raw_stages):
        where = f"manifest.stages[{index}]"
        if not isinstance(raw, dict):
            raise TrendInputError(f"{where} 必须为对象")
        stage_no = raw.get("stage")
        if type(stage_no) is not int:
            raise TrendInputError(f"{where}.stage 必须为整数")
        if last_stage is not None and stage_no <= last_stage:
            raise TrendInputError(f"{where}.stage 必须严格递增（时间顺序异常）")
        batch = raw.get("main_batch_id")
        if not isinstance(batch, str) or not batch.strip():
            raise TrendInputError(f"{where}.main_batch_id 必须为非空字符串")
        if batch in seen_batches:
            raise TrendInputError(f"{where}.main_batch_id 重复: {batch}")
        seen_batches.add(batch)
        batch_ids = raw.get("batch_ids")
        if batch_ids is not None and (not isinstance(batch_ids, list) or batch not in batch_ids):
            raise TrendInputError(f"{where}.main_batch_id 必须在 batch_ids 中")
        doc_count = raw.get("doc_count")
        if type(doc_count) is not int or doc_count <= 0:
            raise TrendInputError(f"{where}.doc_count 必须为正整数")
        week_raw = raw.get("week") or raw.get("date")
        date_raw = raw.get("date") or raw.get("week")
        if not isinstance(week_raw, str) or not isinstance(date_raw, str):
            raise TrendInputError(f"{where} 缺少 week/date 字符串")
        try:
            week_date = date_cls.fromisoformat(week_raw[:10])
            date_cls.fromisoformat(date_raw[:10])
        except ValueError as exc:
            raise TrendInputError(f"{where} 的模拟周不是 ISO 日期: {week_raw!r}") from exc
        if last_week is not None and week_date < last_week:
            raise TrendInputError(f"{where} 的模拟周早于上一阶段（时间顺序异常）")
        last_week, last_stage = week_date, stage_no
        stages.append({
            **raw, "stage": stage_no, "main_batch_id": batch, "doc_count": doc_count,
            "week": week_raw, "date": date_raw, "week_date": week_date.isoformat(),
        })
    return stages


def resolve_anchors(manifest: dict[str, Any], anchors: Sequence[str] | None = None) -> list[str]:
    """解析锚点批次；必须按 manifest 阶段顺序给出，否则明确拒绝（时间顺序异常）。"""
    stages = manifest_stages(manifest)
    ordered = [stage["main_batch_id"] for stage in stages]
    if anchors is None:
        return ordered
    selected = [str(anchor) for anchor in anchors]
    if not selected:
        raise TrendInputError("anchors 不能为空")
    if len(set(selected)) != len(selected):
        raise TrendInputError("anchors 含重复批次")
    unknown = [anchor for anchor in selected if anchor not in ordered]
    if unknown:
        raise TrendInputError(f"anchors 不在 manifest 阶段中: {unknown}")
    positions = [ordered.index(anchor) for anchor in selected]
    if positions != sorted(positions):
        raise TrendInputError("anchors 必须按 manifest 阶段顺序升序传入（时间顺序异常）")
    return selected


# ---------------------------------------------------------------------------
# 隔离副本：仅此处写入 comparison_series，原始库绝不修改
# ---------------------------------------------------------------------------

def _digest_without_series(payload: dict[str, Any]) -> str:
    clone = json.loads(json.dumps(payload, ensure_ascii=False))
    for scope in clone.get("scopes") or []:
        if isinstance(scope, dict):
            provenance = scope.get("provenance")
            if isinstance(provenance, dict):
                provenance.pop("comparison_series", None)
    return hashlib.sha256(_canonical(clone).encode("utf-8")).hexdigest()


def build_declaration(
    *, series_id: str = DEFAULT_SERIES_ID, policy: str = COMPARISON_SERIES_POLICY,
    version: int = COMPARISON_SERIES_VERSION, corpus_axis: str = DEFAULT_CORPUS_AXIS,
    metric_ids: Sequence[str] = DEFAULT_METRICS,
) -> dict[str, Any]:
    """构造并校验一份 comparison_series 声明（与 shared_input 使用同一解析器）。"""
    raw = {
        "series_id": series_id, "policy": policy, "version": version,
        "corpus_axis": corpus_axis, "metric_ids": list(metric_ids),
    }
    parsed, issue = parse_comparison_series(raw)
    if parsed is None or issue:
        raise TrendInputError(issue or "comparison_series 声明无效")
    return parsed.as_dict()


def prepare_validation_copy(
    source_db: str | Path, dest_db: str | Path, *,
    anchors: Sequence[str],
    series_id: str = DEFAULT_SERIES_ID,
    policy: str = COMPARISON_SERIES_POLICY,
    version: int = COMPARISON_SERIES_VERSION,
    corpus_axis: str = DEFAULT_CORPUS_AXIS,
    metric_ids: Sequence[str] = DEFAULT_METRICS,
    overwrite: bool = False,
) -> dict[str, Any]:
    """复制共享库到隔离副本，并为指定批次的所有 scopes 补写验证用 comparison_series。

    - 源库只读：先记录 SHA256，复制后再次核对，源库从未打开写入；
    - 副本中只新增 ``provenance.comparison_series``；逐行对比“去掉该字段后的
      caliber_json 摘要”，确保分数、指纹、目标线、证据等原始内容未改；
    - 目标副本已存在时默认拒绝覆盖（``overwrite=True`` 才重建）；
    - 已有不同声明时拒绝覆盖，避免把别的声明静默改掉。

    返回声明差异清单（``diff``）与来源/目标 SHA256，供审计与交接引用。
    """
    source = Path(source_db).resolve()
    dest = Path(dest_db).resolve()
    if not source.is_file():
        raise TrendInputError(f"源共享库不存在: {source}")
    if source == dest:
        raise TrendInputError("隔离副本路径不能等于源共享库")
    if dest.exists() and not overwrite:
        raise TrendInputError(f"隔离副本已存在，拒绝覆盖: {dest}（如需重建请显式 overwrite=True）")
    batch_list = [str(anchor) for anchor in anchors]
    if not batch_list or len(set(batch_list)) != len(batch_list):
        raise TrendInputError("anchors 必须为非空且不重复的批次列表")
    declaration = build_declaration(
        series_id=series_id, policy=policy, version=version,
        corpus_axis=corpus_axis, metric_ids=metric_ids,
    )
    source_sha_before = _sha256_file(source)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest.with_name(dest.name + ".tmp")
    if temp_path.exists():
        temp_path.unlink()
    shutil.copyfile(source, temp_path)
    diff: list[dict[str, Any]] = []
    rows_changed = 0
    rows_total = 0
    try:
        with closing(sqlite3.connect(temp_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in batch_list)
            rows = db.execute(
                f"""SELECT r.id run_id, r.run_code, m.id run_metric_id, m.metric_code, m.caliber_json
                    FROM run r JOIN run_metric m ON m.run_id = r.id
                    WHERE r.run_code IN ({placeholders})
                    ORDER BY r.id, m.metric_code""",
                tuple(batch_list),
            ).fetchall()
            found = {row[1] for row in rows}
            missing = [anchor for anchor in batch_list if anchor not in found]
            if missing:
                raise TrendInputError(f"共享库找不到隔离副本所需批次: {missing}")
            for run_id, run_code, metric_row_id, metric_code, caliber in rows:
                rows_total += 1
                try:
                    payload = json.loads(caliber)
                except (TypeError, ValueError) as exc:
                    raise TrendInputError(f"批次 {run_code}/{metric_code} 的 caliber_json 非法: {exc}") from exc
                if not isinstance(payload, dict) or not isinstance(payload.get("scopes"), list):
                    raise TrendInputError(f"批次 {run_code}/{metric_code} 缺少 caliber_json.scopes")
                digest_before = _digest_without_series(payload)
                changed = False
                for index, scope in enumerate(payload["scopes"]):
                    if not isinstance(scope, dict):
                        continue
                    provenance = scope.get("provenance")
                    if not isinstance(provenance, dict):
                        provenance = {}
                        scope["provenance"] = provenance
                    existing = provenance.get("comparison_series")
                    if existing is None:
                        provenance["comparison_series"] = json.loads(json.dumps(declaration))
                        action = "added"
                        changed = True
                    elif existing == declaration:
                        action = "already_present"
                    else:
                        raise TrendInputError(
                            f"批次 {run_code}/{metric_code} scopes[{index}] 已有不同的 comparison_series，"
                            "拒绝覆盖（不静默改写声明）"
                        )
                    diff.append({
                        "run_code": run_code,
                        "run_id": run_id,
                        "metric_code": metric_code,
                        "scope_index": index,
                        "metric_run_id": scope.get("metric_run_id"),
                        "action": action,
                        "value_unchanged": True,
                        "corpus_fingerprint": _raw_corpus_fingerprint(scope),
                        "comparison_series": json.loads(json.dumps(declaration)),
                    })
                digest_after = _digest_without_series(payload)
                if digest_before != digest_after:
                    raise TrendInputError(
                        f"批次 {run_code}/{metric_code} 除 comparison_series 外内容发生变化，拒绝写入"
                    )
                if changed:
                    db.execute(
                        "UPDATE run_metric SET caliber_json = ? WHERE id = ?",
                        (json.dumps(payload, ensure_ascii=False, separators=(",", ":")), metric_row_id),
                    )
                    rows_changed += 1
            db.commit()
        os.replace(temp_path, dest)
    except Exception:
        if temp_path.exists():
            temp_path.unlink()
        raise
    source_sha_after = _sha256_file(source)
    if source_sha_after != source_sha_before:
        raise TrendInputError("源共享库在复制期间发生变化；副本不可作为一致快照")
    dest_sha = _sha256_file(dest)
    added = sum(1 for item in diff if item["action"] == "added")
    already = sum(1 for item in diff if item["action"] == "already_present")
    return {
        "kind": "local_validation_supplement",
        "note": (
            "仅在隔离副本按《语料增长趋势可比性方案》补写 comparison_series 供本地验证；"
            "非评测侧正式写入，原始共享库未修改；分数、指纹、目标线与证据均未改动。"
        ),
        "source_db": str(source),
        "dest_db": str(dest),
        "source_sha256_before": source_sha_before,
        "source_sha256_after": source_sha_after,
        "source_unchanged": source_sha_after == source_sha_before,
        "dest_sha256": dest_sha,
        "anchors": batch_list,
        "declaration": declaration,
        "rows_total": rows_total,
        "rows_changed": rows_changed,
        "scopes_total": len(diff),
        "scopes_added": added,
        "scopes_already_present": already,
        "content_digest_without_series_unchanged": True,
        "content_digest_scope": (
            "逐行对比每个 run_metric.caliber_json 去掉 provenance.comparison_series 后的 SHA256；"
            "摘要一致说明值、指纹、目标线、证据、版本等原始字段未变。"
        ),
        "diff": diff,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _raw_corpus_fingerprint(scope: dict[str, Any]) -> Any:
    provenance = scope.get("provenance") if isinstance(scope.get("provenance"), dict) else {}
    stamps = provenance.get("fingerprints") if isinstance(provenance.get("fingerprints"), dict) else {}
    values = [stamp.get("corpus") for stamp in stamps.values() if isinstance(stamp, dict)]
    return values[0] if len(values) == 1 else values


# ---------------------------------------------------------------------------
# 只读原始索引：run 元数据 + 选中指标 scopes 的原始证据/CI/目标标签定位
# ---------------------------------------------------------------------------

def _load_raw_index(db_path: Path, anchors: Sequence[str], metrics: Sequence[str]) -> dict[str, Any]:
    runs: dict[str, dict[str, Any]] = {}
    scopes: dict[tuple[str, str, int], dict[str, Any]] = {}
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        placeholders = ",".join("?" for _ in anchors)
        for row in db.execute(
            f"""SELECT r.id run_id, r.run_code, r.started_at, r.finished_at, r.status, r.level,
                       r.operator, r.adapter_code_snapshot adapter_code, s.system_code target_id
                FROM run r JOIN adapter a ON a.id = r.adapter_id JOIN system s ON s.id = a.system_id
                WHERE r.run_code IN ({placeholders}) ORDER BY r.id""",
            tuple(anchors),
        ):
            entry = dict(row)
            entry["started_at"] = row["started_at"]
            runs.setdefault(row["run_code"], entry)
        if metrics and runs:
            metric_marks = ",".join("?" for _ in metrics)
            rows = db.execute(
                f"""SELECT r.run_code, r.id run_id, m.id run_metric_id, m.metric_code, m.caliber_json
                    FROM run r JOIN run_metric m ON m.run_id = r.id
                    WHERE r.run_code IN ({placeholders}) AND m.metric_code IN ({metric_marks})
                    ORDER BY r.id, m.metric_code""",
                (*anchors, *metrics),
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["caliber_json"])
                except (TypeError, ValueError):
                    continue
                raw_scopes = payload.get("scopes") if isinstance(payload, dict) else None
                if not isinstance(raw_scopes, list):
                    continue
                for index, scope in enumerate(raw_scopes):
                    if not isinstance(scope, dict):
                        continue
                    provenance = scope.get("provenance") if isinstance(scope.get("provenance"), dict) else {}
                    interval = scope.get("confidence_interval") if isinstance(scope.get("confidence_interval"), dict) else {}
                    target = scope.get("target") if isinstance(scope.get("target"), dict) else {}
                    evidence_refs = scope.get("evidence_refs")
                    scoring_refs = scope.get("scoring_evidence_refs")
                    scopes[(row["run_code"], row["metric_code"], index)] = {
                        "run_metric_id": row["run_metric_id"],
                        "run_id": row["run_id"],
                        "batch_id": scope.get("batch_id"),
                        "task_id": scope.get("task_id"),
                        "tested_system": scope.get("tested_system"),
                        "adapter_id": scope.get("adapter_id"),
                        "metric_run_id": scope.get("metric_run_id"),
                        "name": scope.get("name"),
                        "target": target,
                        "confidence_interval": {
                            "level": interval.get("level"), "method": interval.get("method"),
                        },
                        "evidence_refs": [ref for ref in evidence_refs if isinstance(ref, str)]
                        if isinstance(evidence_refs, list) else [],
                        "scoring_evidence_refs": [ref for ref in scoring_refs if isinstance(ref, str)]
                        if isinstance(scoring_refs, list) else [],
                        "fingerprints": provenance.get("fingerprints")
                        if isinstance(provenance.get("fingerprints"), dict) else {},
                        "dataset_versions": provenance.get("dataset_versions")
                        if isinstance(provenance.get("dataset_versions"), dict) else {},
                        "qualification": scope.get("qualification"),
                        "presentation": scope.get("presentation"),
                        "coverage": scope.get("coverage"),
                        "record_kind": scope.get("record_kind"),
                        "source_status": scope.get("status"),
                        "source_reason": scope.get("reason"),
                    }
    return {"runs": runs, "scopes": scopes}


# ---------------------------------------------------------------------------
# 规则摘要与状态
# ---------------------------------------------------------------------------

def _rule_summary(rule: DegradationRule) -> dict[str, Any]:
    pre = rule.preconditions
    return {
        "rule_id": rule.rule_id,
        "rule_version": rule.rule_version,
        "rule_ref": rule.ref(),
        "source": rule.source,
        "metric_ids": list(rule.applies_to.metric_ids),
        "scenarios": list(rule.applies_to.scenarios),
        "window_periods": rule.window_periods,
        "threshold_type": rule.threshold_type.value,
        "threshold_value": rule.threshold_value,
        "min_sample_size": pre.min_sample_size,
        "same_dataset_version": pre.same_dataset_version,
        "require_formal": pre.require_formal,
        "require_reportable": pre.require_reportable,
        "require_ci_confirmation": pre.require_ci_confirmation,
        "require_evidence": pre.require_evidence,
        "action": rule.action.value,
        "enabled": rule.enabled,
    }


def _rules_summary(rules: RuleSet, rules_path: Path) -> dict[str, Any]:
    return {
        "path": str(rules_path),
        "rules_version": rules.rules_version,
        "rules_sha256": rules.file_sha256,
        "is_example": rules.is_example,
        "review_pending": rules.review_pending,
        "loaded_with_preview": True,
        "rules": [_rule_summary(rule) for rule in rules.rules],
    }


def _active_rules(rules: RuleSet, metric_id: str) -> list[DegradationRule]:
    """候选中启用的规则（与 RuleSet.active_for 一致；预演也只读取启用规则）。"""
    return rules.active_for(metric_id)


def _required_periods(active: Sequence[DegradationRule]) -> int | None:
    return max((rule.window_periods for rule in active), default=None)


def _resolve_state(
    *, metric_id: str, sample: Any, results: Sequence[dict[str, Any]],
    issues: Sequence[dict[str, Any]], active: Sequence[DegradationRule],
    required_periods: int | None, missing: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """把 Perception 的规则结果/问题归并为逐指标窗口状态与可读原因。"""
    reasons: list[str] = [str(item["reason"]) for item in results if item.get("reason")]
    reasons.extend(str(item["reason"]) for item in issues if item.get("reason"))
    if sample is None:
        reason = "；".join(dict.fromkeys(reasons)) or "当前锚点批次缺该指标测点"
        if missing:
            reason += "；缺期：" + "、".join(
                f"阶段{item.get('stage', '?')}（{item.get('reason', '无测点')}）" for item in missing
            )
        return {
            "state": "missing", "state_label": STATE_LABELS["missing"], "reason": reason,
            "rule_results": [],
        }
    states: list[str] = []
    for item in results:
        states.append(_RULE_STATUS_TO_STATE.get(str(item.get("status")), "rule_config_error"))
    for item in issues:
        mapped = _ISSUE_STATUS_TO_STATE.get(str(item.get("status")))
        if mapped:
            states.append(mapped)
    if not active:
        states.append("rule_config_error")
        if not issues:
            reasons.append(f"指标 {metric_id} 没有适用的已启用规则")
    if not states:
        if required_periods is not None and len(sample.periods) < required_periods:
            states.append("window_insufficient")
        elif any(status != "MEASURABLE" for status in sample.result_statuses):
            states.append("result_not_ready")
        else:
            states.append("missing")
    state = min(states, key=lambda item: STATE_PRIORITY.index(item) if item in STATE_PRIORITY else 99)
    if state == "window_insufficient":
        shortfall = f"窗口不足：需要 {required_periods} 期，锚点连续可用 {len(sample.periods)} 期"
        if missing:
            shortfall += "；缺期：" + "、".join(
                f"阶段{item.get('stage', '?')}（{item.get('reason', '无测点')}）" for item in missing
            )
        reasons.insert(0, shortfall)
    if state == "missing" and missing:
        reasons.append("缺期：" + "、".join(
            f"阶段{item.get('stage', '?')}（{item.get('reason', '无测点')}）" for item in missing
        ))
    unique = list(dict.fromkeys(reason for reason in reasons if reason))
    return {
        "state": state,
        "state_label": STATE_LABELS[state],
        "reason": "；".join(unique),
        "rule_results": list(results),
    }


# ---------------------------------------------------------------------------
# 单点/前缀/规则窗口的展示数据
# ---------------------------------------------------------------------------

def _point_summary(
    point: SharedPoint, stage: dict[str, Any], raw_scope: dict[str, Any] | None,
    shared_db: Path, previous: SharedPoint | None, previous_stage: Any,
) -> dict[str, Any]:
    delta = _pp_delta(point.value, previous.value if previous is not None else None)
    target = point.effective_target
    raw_target = (raw_scope or {}).get("target") or {}
    interval = (raw_scope or {}).get("confidence_interval") or {}
    ci_lower, ci_upper = point.ci
    low_display, high_display = _value_display(ci_lower), _value_display(ci_upper)
    target_dict = None
    if target is not None:
        target_dict = {
            "value": target.value,
            "relation": target.relation,
            "tolerance_pp": target.tolerance_pp,
            "source": target.source,
            "effective_from": target.effective_from,
            "effective_to": target.effective_to,
            "label": raw_target.get("label"),
            "operator": raw_target.get("operator"),
            "unit": raw_target.get("unit"),
            "display": _target_display(target),
        }
    corpus = _single_corpus(point)
    corpus_fingerprints = {
        code: {"corpus": stamp.get("corpus"), "dataset": stamp.get("dataset")}
        for code, stamp in point.fingerprints.items()
    }
    return {
        "stage": stage["stage"],
        "week": stage["simulated_week"],
        "week_kind": "simulated_week",
        "formal_observation_period": False,
        "batch_id": point.run_code,
        "run_id": point.run_id,
        "run_code": point.run_code,
        "metric_id": point.metric_id,
        "metric_run_id": point.metric_run_id,
        "scope_key": point.scope_key,
        "scope_index": point.scope_index,
        "doc_count": stage["doc_count"],
        "chunk_count": stage.get("chunk_count"),
        "unique_doc_keys": stage.get("unique_doc_keys"),
        "value": point.value,
        "value_display": _value_display(point.value, 4),
        "unit": point.unit,
        "sample_size": point.sample.get("valid_count"),
        "sample": {key: point.sample.get(key) for key in ("valid_count", "total_count", "excluded_count")},
        "ci": {
            "level": interval.get("level"),
            "method": interval.get("method"),
            "lower": ci_lower,
            "upper": ci_upper,
            "lower_display": low_display,
            "upper_display": high_display,
            "display": f"[{low_display if low_display is not None else '—'}, "
                       f"{high_display if high_display is not None else '—'}]",
        },
        "target": target_dict,
        "corpus_fingerprint": corpus,
        "corpus_fingerprints": corpus_fingerprints,
        "dataset_version": point.dataset_label,
        "dataset_versions": dict(point.dataset_versions),
        "metric_versions": dict(point.metric_versions),
        "probe_version": point.metric_versions.get("probe_version"),
        "scoring_version": point.metric_versions.get("scoring_version"),
        "registry_version": point.metric_versions.get("registry_version"),
        "record_kind": point.record_kind,
        "source_status": point.source_status,
        "reportable": point.reportable,
        "qualification_reason": point.qualification_reason,
        "sample_eligible": point.sample_eligible,
        "coverage_complete": point.coverage_complete,
        "status": point.status,
        "status_reason": point.reason,
        "comparison_issue": point.comparison_issue,
        "comparison_series": point.comparison_series.as_report_dict()
        if point.comparison_series is not None and point.comparison_series_issue is None else None,
        "comparison_series_authorized": point.comparison_series_authorized,
        "comparison_series_issue": point.comparison_series_issue,
        "comparison_key_kind": point.comparison_key_kind,
        "comparison_key": point.comparison_key,
        "computed_at": _utc_text(point.computed_at),
        "started_at": _utc_text(point.started_at),
        "evidence": {
            "index_key": f"{point.run_code}|{point.metric_id}",
            "refs_total": len(point.evidence_refs),
            "refs_sample": list(point.evidence_refs[:3]),
            "refs_tail": list(point.evidence_refs[-1:]),
            "declared_evidence_refs_total": len((raw_scope or {}).get("evidence_refs") or [])
            if raw_scope else None,
            "scoring_evidence_refs_total": len((raw_scope or {}).get("scoring_evidence_refs") or [])
            if raw_scope else None,
            "scoring_evidence_refs": list((raw_scope or {}).get("scoring_evidence_refs") or [])
            if raw_scope else [],
            "invalid_refs": list(point.invalid_evidence_refs),
            "issue": point.evidence_issue,
        },
        "raw_locator": {
            "shared_db": str(shared_db),
            "run_metric_id": (raw_scope or {}).get("run_metric_id"),
            "run_id": point.run_id,
            "run_code": point.run_code,
            "metric_code": point.metric_id,
            "scope_index": point.scope_index,
            "json_path": (
                f"run_metric[metric_code={point.metric_id}].caliber_json.scopes[{point.scope_index}]"
            ),
            "metric_run_id": point.metric_run_id,
            "batch_id_scope": (raw_scope or {}).get("batch_id"),
            "evidence_query": f"SELECT evidence_code FROM evidence WHERE related_run_id = {point.run_id}",
        },
        "delta_prev_pp": delta["pp"],
        "delta_prev_pp_display": delta["display"],
        "delta_prev_pp_unrounded": delta["unrounded"],
        "delta_prev_from_stage": previous_stage,
    }


def _point_brief(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {key: entry.get(key) for key in (
        "stage", "week", "batch_id", "doc_count", "value", "value_display", "sample_size",
        "ci", "target", "corpus_fingerprint", "dataset_version", "comparison_key_kind",
        "delta_prev_pp", "delta_prev_pp_display", "delta_prev_from_stage",
    )}


def _brief_from_sample(sample: Any, position: int, week: str) -> dict[str, Any]:
    """规则窗口期次在 manifest 前缀中找不到时（例如自定义锚点）的最小展示。"""
    value = sample.values[position] if position < len(sample.values) else None
    return {
        "stage": None, "week": week,
        "batch_id": sample.batch_ids[position] if position < len(sample.batch_ids) else None,
        "value": value, "value_display": _value_display(value, 4),
        "sample_size": sample.sample_sizes[position] if position < len(sample.sample_sizes) else None,
        "doc_count": None, "corpus_fingerprint": None, "dataset_version": None,
        "comparison_key_kind": None, "display_source": "sample_only",
    }


def _build_prefix(
    *, metric_id: str, scope_key: str | None, stage_points: dict[int, list[SharedPoint]],
    prefix_stages: Sequence[dict[str, Any]], raw_index: dict[str, Any], shared_db: Path,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    previous: SharedPoint | None = None
    previous_stage: int | None = None
    for stage in prefix_stages:
        candidates = stage_points.get(stage["index"], [])
        if not candidates:
            missing.append({
                "stage": stage["stage"], "week": stage["simulated_week"],
                "batch_id": stage["batch_id"], "reason": "该阶段未提供该指标/分项测点",
            })
            continue
        if len(candidates) > 1:
            missing.append({
                "stage": stage["stage"], "week": stage["simulated_week"],
                "batch_id": stage["batch_id"],
                "reason": f"同一批次同一分项存在 {len(candidates)} 个候选测点，未选定基线",
            })
            continue
        point = candidates[0]
        raw_scope = raw_index["scopes"].get((point.run_code, metric_id, point.scope_index or 0))
        entry = _point_summary(point, stage, raw_scope, shared_db, previous, previous_stage)
        entries.append(entry)
        previous, previous_stage = point, stage["stage"]
    values = [entry["value"] for entry in entries]
    current = entries[-1] if entries else None
    previous_entry = entries[-2] if len(entries) >= 2 else None
    first = entries[0] if entries else None
    delta_prev = _pp_delta(current["value"] if current else None, previous_entry["value"] if previous_entry else None)
    delta_first = _pp_delta(current["value"] if current else None, first["value"] if first else None)
    return {
        "expected_periods": len(prefix_stages),
        "available_periods": len(entries),
        "stage_numbers": [entry["stage"] for entry in entries],
        "periods": entries,
        "missing": missing,
        "values_raw": values,
        "first": _point_brief(first),
        "previous": _point_brief(previous_entry),
        "current": _point_brief(current),
        "delta_prev_pp": delta_prev["pp"],
        "delta_prev_pp_display": delta_prev["display"],
        "delta_prev_pp_unrounded": delta_prev["unrounded"],
        "delta_first_pp": delta_first["pp"],
        "delta_first_pp_display": delta_first["display"],
        "delta_first_pp_unrounded": delta_first["unrounded"],
        "delta_first_base_stage": first["stage"] if first else None,
        "trend": _classify_trend(values),
    }


def _build_rule_window(
    *, sample: Any, prefix: dict[str, Any], required_periods: int | None,
) -> dict[str, Any]:
    """规则真正看到/求值的窗口（最近 N 期），与完整前缀分别标注。"""
    if sample is None:
        return {
            "required_periods": required_periods, "available_periods": 0, "complete": False,
            "stages": [], "periods": [], "values_raw": [],
            "first": None, "previous": None, "current": None,
            "delta_prev_pp": None, "delta_prev_pp_display": None, "delta_prev_pp_unrounded": None,
            "delta_first_pp": None, "delta_first_pp_display": None, "delta_first_pp_unrounded": None,
            "trend": _classify_trend([]), "source": "no_anchor_sample",
        }
    entries_by_batch = {entry["batch_id"]: entry for entry in prefix["periods"]}
    entries_by_week = {entry["week"]: entry for entry in prefix["periods"]}
    entries: list[dict[str, Any]] = []
    for position, week in enumerate(sample.periods):
        batch = sample.batch_ids[position] if position < len(sample.batch_ids) else None
        entry = entries_by_batch.get(batch) or entries_by_week.get(week)
        entries.append(entry if entry is not None else _brief_from_sample(sample, position, week))
    values = list(sample.values)
    first_value = values[0] if values else None
    current_value = values[-1] if values else None
    previous_value = values[-2] if len(values) >= 2 else None
    delta_first = _pp_delta(current_value, first_value)
    delta_prev = _pp_delta(current_value, previous_value)
    return {
        "required_periods": required_periods,
        "available_periods": len(sample.periods),
        "complete": required_periods is not None and len(sample.periods) >= required_periods,
        "stages": [entry.get("stage") for entry in entries],
        "weeks": list(sample.periods),
        "batch_ids": list(sample.batch_ids),
        "periods": [
            _point_brief(entry) if entry.get("display_source") != "sample_only" else entry
            for entry in entries
        ],
        "values_raw": values,
        "first": _point_brief(entries[0]) if entries else None,
        "previous": _point_brief(entries[-2]) if len(entries) >= 2 else None,
        "current": _point_brief(entries[-1]) if entries else None,
        "delta_prev_pp": delta_prev["pp"],
        "delta_prev_pp_display": delta_prev["display"],
        "delta_prev_pp_unrounded": delta_prev["unrounded"],
        "delta_first_pp": delta_first["pp"],
        "delta_first_pp_display": delta_first["display"],
        "delta_first_pp_unrounded": delta_first["unrounded"],
        "delta_first_base_stage": entries[0].get("stage") if entries else None,
        "trend": _classify_trend(values),
        "source": "perception_metric_sample",
    }


# ---------------------------------------------------------------------------
# 候选规则预演（仅 PerceptionStage + mock 上下文；不落库）
# ---------------------------------------------------------------------------

def _run_preview(
    rules: RuleSet, data: PerceptionInput, selected_metrics: Sequence[str], run_id: str,
) -> tuple[tuple[Any, ...], Any, int]:
    wanted = set(selected_metrics)
    samples = tuple(sample for sample in data.metric_samples if sample.metric_id in wanted)
    ctx = RunContext(
        run_id=run_id, target_id=data.target_id, trigger_level=TriggerLevel.T2,
        trigger_source="corpus-trend-preview", trigger_time=utcnow(), budget=BudgetLedger(),
        is_mock=True,
    )
    PerceptionStage(rules, PerceptionInput(data.target_id, samples, data.trigger_type, data.is_mock)).run(ctx)
    if ctx.perception is None:  # pragma: no cover - PerceptionStage 必然写入 ctx.perception
        raise TrendInputError("候选规则预演未产生感知结果")
    return samples, ctx.perception, ctx.budget.llm_calls


def _assessment_payload(perception: Any, *, llm_calls: int) -> dict[str, Any]:
    dump = perception.model_dump(mode="json")
    detail = dump.get("detail") or {}
    return {
        "outcome": dump.get("outcome"),
        "reason": dump.get("reason"),
        "rule_results": dump.get("rule_results") or [],
        "rules_review_pending": detail.get("rules_review_pending"),
        "incident_persisted": detail.get("incident_persisted", False) is True,
        "metric_issues": detail.get("metric_issues") or [],
        "rule_coverage": detail.get("rule_coverage") or [],
        "llm_calls": llm_calls,
        "planning_started": False,
        "attribution_started": False,
        "execution_started": False,
    }


def _filter_rule_results(
    rule_results: Sequence[dict[str, Any]], metric_id: str, scope_key: str | None,
) -> list[dict[str, Any]]:
    return [
        item for item in rule_results
        if item.get("metric_id") == metric_id
        and (item.get("scope_key") in (None, scope_key))
    ]


def _filter_issues(
    metric_issues: Sequence[dict[str, Any]], metric_id: str, scope_key: str | None,
) -> list[dict[str, Any]]:
    return [
        item for item in metric_issues
        if item.get("metric_id") == metric_id
        and (item.get("scope_key") in (None, scope_key))
    ]


def _rule_result_rows(results: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for item in results:
        state = _RULE_STATUS_TO_STATE.get(str(item.get("status")), "rule_config_error")
        rows.append({
            "rule_id": item.get("rule_id"),
            "rule_version": item.get("rule_version"),
            "rule_ref": f"{item.get('rule_id')}@{item.get('rule_version')}",
            "status": item.get("status"),
            "matched": bool(item.get("matched")),
            "reason": item.get("reason"),
            "state": state,
            "state_label": STATE_LABELS[state],
            "candidate_only": True,
        })
    return rows


def _comparability_summary(points: Sequence[SharedPoint]) -> dict[str, Any]:
    keys = [point.comparison_key for point in points]
    distinct_keys = list(dict.fromkeys(keys))
    digests = list(dict.fromkeys(
        hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] for key in keys
    ))
    anchor = points[-1] if points else None
    raw_corpus = [
        {"batch_id": point.run_code, "corpus_fingerprint": _single_corpus(point)}
        for point in points
    ]
    kinds = list(dict.fromkeys(point.comparison_key_kind for point in points))
    return {
        "declared": bool(anchor and (anchor.comparison_series is not None or anchor.comparison_series_issue)),
        "authorized": bool(anchor and anchor.comparison_series_authorized),
        "series_id": anchor.comparison_series.series_id if anchor and anchor.comparison_series else None,
        "series_policy": anchor.comparison_series.policy if anchor and anchor.comparison_series else None,
        "key_kinds": kinds,
        "keys_equal": len(distinct_keys) == 1,
        "distinct_keys": len(distinct_keys),
        "comparison_key_digests": digests,
        "comparison_key_note": "完整 comparison_key 见各期 periods[].comparison_key；此处仅存键摘要。",
        "raw_corpus_fingerprints": raw_corpus,
        "raw_corpus_distinct": len({item["corpus_fingerprint"] for item in raw_corpus if item["corpus_fingerprint"]}),
        "raw_fingerprints_preserved": all(
            bool(point.fingerprints) for point in points
        ) if points else False,
    }


def _metric_entry(
    *, metric_id: str, scope_key: str | None, sample: Any, stage_points: dict[int, list[SharedPoint]],
    prefix_stages: Sequence[dict[str, Any]], stages_by_batch: dict[str, dict[str, Any]],
    rules: RuleSet, raw_index: dict[str, Any], shared_db: Path,
    perception: dict[str, Any], active: Sequence[DegradationRule],
) -> dict[str, Any]:
    required = _required_periods(active)
    prefix = _build_prefix(
        metric_id=metric_id, scope_key=scope_key, stage_points=stage_points,
        prefix_stages=prefix_stages, raw_index=raw_index, shared_db=shared_db,
    )
    rule_window = _build_rule_window(sample=sample, prefix=prefix, required_periods=required)
    results = _filter_rule_results(perception["rule_results"], metric_id, scope_key)
    issues = _filter_issues(perception["metric_issues"], metric_id, scope_key)
    resolved = _resolve_state(
        metric_id=metric_id, sample=sample, results=results, issues=issues, active=active,
        required_periods=required, missing=prefix["missing"],
    )
    sample_issues = []
    if sample is not None:
        for position, reason in enumerate(sample.point_comparison_issues):
            if reason:
                sample_issues.append({
                    "period": sample.periods[position] if position < len(sample.periods) else None,
                    "batch_id": sample.batch_ids[position] if position < len(sample.batch_ids) else None,
                    "reason": reason,
                })
    anchor_points = stage_points.get(prefix_stages[-1]["index"], []) if prefix_stages else []
    ordered_points = [
        point
        for stage in prefix_stages
        for point in stage_points.get(stage["index"], [])
    ]
    comparability = _comparability_summary(ordered_points)
    if anchor_points:
        anchor = anchor_points[0]
        comparability["anchor_comparison_issue"] = anchor.comparison_issue
        comparability["anchor_evidence_refs_total"] = len(anchor.evidence_refs)
    rules_rows = [_rule_summary(rule) for rule in active]
    state = resolved["state"]
    return {
        "metric_id": metric_id,
        "label": METRIC_LABELS.get(metric_id, metric_id),
        "role": METRIC_ROLES.get(metric_id, "custom"),
        "scope_key": scope_key,
        "dataset": prefix["current"]["dataset_version"] if prefix["current"] else (
            sample.dataset_version if sample is not None else None
        ),
        "unit": prefix["periods"][-1]["unit"] if prefix["periods"] else None,
        "required_periods": required,
        "rules": rules_rows,
        "state": state,
        "state_label": STATE_LABELS[state],
        "reason": resolved["reason"],
        "candidate_rule_hit": state == "candidate_matched",
        "candidate_hit_note": (
            "候选规则命中，仅 review_pending 预览；不建单、不归因、不执行。"
            if state == "candidate_matched" else None
        ),
        "preview_only": True,
        "rule_results": _rule_result_rows(results),
        "sample_issues": sample_issues,
        "prefix": prefix,
        "rule_window": rule_window,
        "trend": prefix["trend"],
        "window_trend": rule_window["trend"],
        "current": prefix["current"],
        "previous": prefix["previous"],
        "first": prefix["first"],
        "delta_prev_pp": prefix["delta_prev_pp"],
        "delta_prev_pp_display": prefix["delta_prev_pp_display"],
        "delta_prev_pp_unrounded": prefix["delta_prev_pp_unrounded"],
        "delta_first_pp": prefix["delta_first_pp"],
        "delta_first_pp_display": prefix["delta_first_pp_display"],
        "delta_first_pp_unrounded": prefix["delta_first_pp_unrounded"],
        "delta_first_base_stage": prefix["delta_first_base_stage"],
        "window_delta_pp": rule_window["delta_first_pp"],
        "window_delta_pp_display": rule_window["delta_first_pp_display"],
        "window_delta_pp_unrounded": rule_window["delta_first_pp_unrounded"],
        "window_delta_base_stage": rule_window["delta_first_base_stage"],
        "comparability": comparability,
    }


def _watch_entry(
    *, metric_id: str, sample: Any, anchor_points: Sequence[SharedPoint],
    rules: RuleSet, perception: dict[str, Any],
) -> dict[str, Any]:
    active = _active_rules(rules, metric_id)
    required = _required_periods(active)
    results = _filter_rule_results(perception["rule_results"], metric_id, sample.scope_key if sample else None)
    issues = _filter_issues(perception["metric_issues"], metric_id, sample.scope_key if sample else None)
    resolved = _resolve_state(
        metric_id=metric_id, sample=sample, results=results, issues=issues, active=active,
        required_periods=required, missing=[],
    )
    sample_issues = []
    if sample is not None:
        for position, reason in enumerate(sample.point_comparison_issues):
            if reason:
                sample_issues.append({
                    "period": sample.periods[position] if position < len(sample.periods) else None,
                    "reason": reason,
                })
    declared = any(
        point.comparison_series is not None or point.comparison_series_issue for point in anchor_points
    )
    authorized = any(point.comparison_series_authorized for point in anchor_points)
    keys = list(dict.fromkeys(sample.point_comparison_keys)) if sample is not None else []
    return {
        "metric_id": metric_id,
        "label": METRIC_LABELS.get(metric_id, metric_id),
        "role": "watch_only",
        "scope_key": sample.scope_key if sample is not None else None,
        "required_periods": required,
        "state": resolved["state"],
        "state_label": STATE_LABELS[resolved["state"]],
        "reason": resolved["reason"],
        "declared": declared,
        "authorized": authorized,
        "series_id": next(
            (point.comparison_series.series_id for point in anchor_points if point.comparison_series), None
        ),
        "comparison_key_kind": anchor_points[0].comparison_key_kind if anchor_points else None,
        "keys_equal": len(keys) <= 1,
        "distinct_keys": len(keys),
        "comparison_issue": anchor_points[0].comparison_issue if anchor_points else None,
        "sample_issues": sample_issues,
        "rule_results": _rule_result_rows(results),
        "candidate_rule_hit": resolved["state"] == "candidate_matched",
        "preview_only": True,
    }


# ---------------------------------------------------------------------------
# manifest 核对
# ---------------------------------------------------------------------------

def _manifest_check(
    stages: Sequence[dict[str, Any]], raw_index: dict[str, Any], main_metrics: Sequence[str],
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    all_issues: list[str] = []
    wanted = set(main_metrics)
    for stage in stages:
        anchor = stage["main_batch_id"]
        run = raw_index["runs"].get(anchor)
        issues: list[str] = []
        run_found = run is not None
        db_started = _parse_ts(run["started_at"]) if run and run.get("started_at") else None
        db_date = db_started.astimezone(timezone.utc).date().isoformat() if db_started else None
        expected_dates = {value for value in (stage.get("week"), stage.get("date")) if value}
        week_matches = bool(db_date and db_date in expected_dates)
        if not run_found:
            issues.append("共享库找不到批次或无法核验被测系统/适配器")
        elif not week_matches:
            issues.append(
                f"共享库 started_at 日期 {db_date!r} 与 manifest 模拟周 {stage.get('week')!r} 不一致"
            )
        raw_scopes = [
            value for (run_code, metric_code, _), value in raw_index["scopes"].items()
            if run_code == anchor and metric_code in wanted
        ]
        corpus_set = sorted({
            corpus for scope in raw_scopes
            for stamp in (scope.get("fingerprints") or {}).values()
            if isinstance(stamp, dict) and (corpus := stamp.get("corpus"))
        })
        expected_corpus = stage.get("corpus_version")
        corpus_matches = len(corpus_set) == 1 and expected_corpus in corpus_set
        if not raw_scopes:
            issues.append("共享库无主指标 scopes，无法核对 corpus 指纹或题卷版本")
        elif not corpus_matches:
            issues.append(
                f"corpus 指纹与 manifest 不一致（DB {corpus_set} / manifest {expected_corpus!r}）"
            )
        dataset_set = sorted({
            version for scope in raw_scopes
            for version in (scope.get("dataset_versions") or {}).values() if version
        })
        expected_dataset = stage.get("dataset_versions")
        dataset_matches = (
            isinstance(expected_dataset, list) and bool(expected_dataset)
            and set(expected_dataset) == set(dataset_set)
        )
        if raw_scopes and not dataset_matches:
            issues.append(
                f"题卷版本与 manifest 不一致（DB {dataset_set} / manifest {expected_dataset!r}）"
            )
        try:
            monday = date_cls.fromisoformat(str(stage.get("week"))[:10]).weekday() == 0
        except ValueError:
            monday = False
        if not monday:
            issues.append(f"manifest 模拟周 {stage.get('week')!r} 不是周一（切周口径需核对）")
        for issue in issues:
            all_issues.append(f"阶段 {stage['stage']}: {issue}")
        checks.append({
            "stage": stage["stage"],
            "batch_id": anchor,
            "run_found": run_found,
            "db_run_id": run.get("run_id") if run else None,
            "db_started_at": run.get("started_at") if run else None,
            "db_finished_at": run.get("finished_at") if run else None,
            "manifest_week": stage.get("week"),
            "week_matches_started_at": week_matches,
            "manifest_corpus_version": expected_corpus,
            "db_corpus_fingerprints": corpus_set,
            "corpus_version_matches": corpus_matches,
            "manifest_dataset_versions": expected_dataset,
            "db_dataset_versions": dataset_set,
            "dataset_versions_match": dataset_matches,
            "doc_count": stage["doc_count"],
            "chunk_count": stage.get("chunk_count"),
            "unique_doc_keys": stage.get("unique_doc_keys"),
            "doc_count_positive": type(stage["doc_count"]) is int and stage["doc_count"] > 0,
            "doc_count_source": "simulation_manifest.json:stages[].doc_count",
            "issues": issues,
            "ok": not issues,
        })
    return {
        "ok": not all_issues,
        "issues": all_issues,
        "checks": checks,
        "notes": [
            "文档量/分块数/唯一文档键来自 simulation_manifest.json（run_metric 不存文档量），按 main_batch_id 对应阶段。",
            "shared 库 started_at 为模拟周时间；actual_eval_started_at/finished_at 才是实际评测时间。",
            "模拟周仅用于四期语料增长验证，不计入正式收益观察期。",
        ],
    }


# ---------------------------------------------------------------------------
# 逐期窗口构建
# ---------------------------------------------------------------------------

def _stage_axis(
    stages: Sequence[dict[str, Any]], anchors: Sequence[str], raw_index: dict[str, Any],
    manifest_check: dict[str, Any],
) -> list[dict[str, Any]]:
    by_batch = {stage["main_batch_id"]: stage for stage in stages}
    checks = {item["batch_id"]: item for item in manifest_check["checks"]}
    axis: list[dict[str, Any]] = []
    for index, anchor in enumerate(anchors, 1):
        stage = by_batch[anchor]
        run = raw_index["runs"].get(anchor) or {}
        axis.append({
            "index": index,
            "stage": stage["stage"],
            "batch_id": anchor,
            "run_id": run.get("run_id"),
            "doc_count": stage["doc_count"],
            "chunk_count": stage.get("chunk_count"),
            "unique_doc_keys": stage.get("unique_doc_keys"),
            "corpus_version": stage.get("corpus_version"),
            "simulated_week": stage["week"],
            "simulated_date": stage["date"],
            "week_kind": "simulated_week",
            "formal_observation_period": False,
            "actual_eval_started_at": stage.get("actual_eval_started_at"),
            "actual_eval_finished_at": stage.get("actual_eval_finished_at"),
            "db_started_at": run.get("started_at"),
            "db_computed_at": None,
            "target_system": run.get("target_id"),
            "adapter": run.get("adapter_code"),
            "manifest_batch_ids": stage.get("batch_ids"),
            "manifest_main_batch_id": anchor,
            "manifest_run_ids": stage.get("run_ids"),
            "dataset_versions": stage.get("dataset_versions"),
            "doc_count_source": "simulation_manifest.json:stages[].doc_count",
            "manifest_check": checks.get(anchor),
        })
    return axis


def _missing_window(
    *, index: int, anchor: str, prefix_stages: Sequence[dict[str, Any]],
    rules: RuleSet, metric_ids: Sequence[str], watch_metrics: Sequence[str],
    load_error: str,
) -> dict[str, Any]:
    metrics = []
    for metric_id in metric_ids:
        active = _active_rules(rules, metric_id)
        resolved = _resolve_state(
            metric_id=metric_id, sample=None, results=[], issues=[], active=active,
            required_periods=_required_periods(active), missing=[],
        )
        metrics.append({
            "metric_id": metric_id,
            "label": METRIC_LABELS.get(metric_id, metric_id),
            "role": METRIC_ROLES.get(metric_id, "custom"),
            "scope_key": None,
            "required_periods": _required_periods(active),
            "rules": [_rule_summary(rule) for rule in active],
            "state": "missing",
            "state_label": STATE_LABELS["missing"],
            "reason": f"共享库找不到锚点批次 {anchor}（{load_error}）",
            "candidate_rule_hit": False,
            "preview_only": True,
            "rule_results": [],
            "sample_issues": [],
            "prefix": {
                "expected_periods": len(prefix_stages), "available_periods": 0,
                "stage_numbers": [], "periods": [], "missing": [],
                "values_raw": [], "first": None, "previous": None, "current": None,
                "delta_prev_pp": None, "delta_prev_pp_display": None, "delta_prev_pp_unrounded": None,
                "delta_first_pp": None, "delta_first_pp_display": None, "delta_first_pp_unrounded": None,
                "delta_first_base_stage": None, "trend": _classify_trend([]),
            },
            "rule_window": _build_rule_window(sample=None, prefix={"periods": []}, required_periods=_required_periods(active)),
            "trend": _classify_trend([]),
            "window_trend": _classify_trend([]),
            "current": None, "previous": None, "first": None,
            "delta_prev_pp": None, "delta_prev_pp_display": None, "delta_prev_pp_unrounded": None,
            "delta_first_pp": None, "delta_first_pp_display": None, "delta_first_pp_unrounded": None,
            "delta_first_base_stage": None, "window_delta_pp": None,
            "window_delta_pp_display": None, "window_delta_pp_unrounded": None,
            "window_delta_base_stage": None,
            "comparability": {
                "declared": False, "authorized": False, "series_id": None, "series_policy": None,
                "key_kinds": [], "keys_equal": False, "distinct_keys": 0,
                "comparison_key_digests": [], "comparison_key_note": "无锚点批次",
                "raw_corpus_fingerprints": [], "raw_corpus_distinct": 0, "raw_fingerprints_preserved": False,
            },
        })
    watch = [{
        "metric_id": metric_id, "label": METRIC_LABELS.get(metric_id, metric_id), "role": "watch_only",
        "scope_key": None, "required_periods": _required_periods(_active_rules(rules, metric_id)),
        "state": "missing", "state_label": STATE_LABELS["missing"],
        "reason": f"共享库找不到锚点批次 {anchor}（{load_error}）",
        "declared": False, "authorized": False, "series_id": None, "comparison_key_kind": None,
        "keys_equal": False, "distinct_keys": 0, "comparison_issue": None,
        "sample_issues": [], "rule_results": [], "candidate_rule_hit": False, "preview_only": True,
    } for metric_id in watch_metrics]
    return {
        "index": index,
        "anchor": anchor,
        "anchors": [stage["main_batch_id"] for stage in prefix_stages],
        "stages": [stage["stage"] for stage in prefix_stages],
        "week": prefix_stages[-1]["week"] if prefix_stages else None,
        "doc_count": prefix_stages[-1]["doc_count"] if prefix_stages else None,
        "available": False,
        "load_error": load_error,
        "perception_outcome": "MISSING",
        "preview_outcome": "MISSING",
        "perception_outcome_note": None,
        "perception_reason": f"共享库找不到锚点批次 {anchor}（{load_error}）",
        "perception": None,
        "review_pending": rules.review_pending,
        "incident_created": False,
        "incident_persisted": False,
        "planning_started": False,
        "attribution_started": False,
        "execution_started": False,
        "llm_calls": 0,
        "metrics": metrics,
        "watch": watch,
    }


def _build_window(
    *, index: int, anchor: str, prefix_stages: Sequence[dict[str, Any]],
    rules: RuleSet, metric_ids: Sequence[str], watch_metrics: Sequence[str],
    shared_db: Path, raw_index: dict[str, Any],
) -> dict[str, Any]:
    stage_axis = prefix_stages
    prefix_run_codes = {stage["batch_id"] for stage in stage_axis}
    stages_by_batch = {stage["batch_id"]: stage for stage in stage_axis}
    try:
        batch = load_shared_batch(shared_db, anchor, rules)
    except ConfigError as exc:
        if getattr(exc, "error_code", None) == "SHARED_RUN_UNKNOWN":
            return _missing_window(
                index=index, anchor=anchor, prefix_stages=prefix_stages, rules=rules,
                metric_ids=metric_ids, watch_metrics=watch_metrics, load_error=exc.message,
            )
        raise TrendInputError(f"无法读取批次 {anchor}: {exc.message}") from exc
    data = batch.perception_input
    _, perception_obj, llm_calls = _run_preview(
        rules, data, metric_ids, f"corpus-trend-preview-{anchor}",
    )
    perception = _assessment_payload(perception_obj, llm_calls=llm_calls)
    prefix_points = [point for point in batch.points if point.run_code in prefix_run_codes]
    metrics: list[dict[str, Any]] = []
    for metric_id in metric_ids:
        active = _active_rules(rules, metric_id)
        samples = [sample for sample in data.metric_samples if sample.metric_id == metric_id]
        scopes = list(dict.fromkeys(
            [sample.scope_key for sample in samples if sample.scope_key is not None]
            + [point.scope_key for point in prefix_points
               if point.metric_id == metric_id and point.scope_key is not None]
        ))
        if not scopes:
            scopes = [None]
        for scope_key in scopes:
            sample = next((item for item in samples if item.scope_key == scope_key), None)
            stage_points: dict[int, list[SharedPoint]] = defaultdict(list)
            for point in prefix_points:
                if point.metric_id != metric_id or point.scope_key != scope_key:
                    continue
                for stage in stage_axis:
                    if point.run_code == stage["batch_id"]:
                        stage_points[stage["index"]].append(point)
            metrics.append(_metric_entry(
                metric_id=metric_id, scope_key=scope_key, sample=sample,
                stage_points=stage_points, prefix_stages=stage_axis, stages_by_batch=stages_by_batch,
                rules=rules, raw_index=raw_index, shared_db=shared_db,
                perception=perception, active=active,
            ))
    watch_rows: list[dict[str, Any]] = []
    if watch_metrics:
        _, watch_obj, watch_llm = _run_preview(
            rules, data, watch_metrics, f"corpus-trend-preview-watch-{anchor}",
        )
        watch_payload = _assessment_payload(watch_obj, llm_calls=watch_llm)
        for metric_id in watch_metrics:
            samples = [sample for sample in data.metric_samples if sample.metric_id == metric_id]
            if not samples:
                active = _active_rules(rules, metric_id)
                resolved = _resolve_state(
                    metric_id=metric_id, sample=None, results=[], issues=[], active=active,
                    required_periods=_required_periods(active), missing=[],
                )
                watch_rows.append({
                    "metric_id": metric_id, "label": METRIC_LABELS.get(metric_id, metric_id),
                    "role": "watch_only", "scope_key": None,
                    "required_periods": _required_periods(active),
                    "state": "missing", "state_label": STATE_LABELS["missing"],
                    "reason": resolved["reason"], "declared": False, "authorized": False,
                    "series_id": None, "comparison_key_kind": None, "keys_equal": False,
                    "distinct_keys": 0, "comparison_issue": None, "sample_issues": [],
                    "rule_results": [], "candidate_rule_hit": False, "preview_only": True,
                })
                continue
            for sample in samples:
                anchor_points = [
                    point for point in prefix_points
                    if point.run_code == anchor and point.metric_id == metric_id
                    and point.scope_key == sample.scope_key
                ]
                watch_rows.append(_watch_entry(
                    metric_id=metric_id, sample=sample, anchor_points=anchor_points,
                    rules=rules, perception=watch_payload,
                ))
    perception_outcome = perception["outcome"]
    preview_outcome = (
        "CANDIDATE_MATCHED_PREVIEW_ONLY" if perception_outcome == "INCIDENT" else perception_outcome
    )
    outcome_note = (
        "PerceptionStage 在 mock 预演中会为命中的候选规则构造内存 Incident；"
        "incident_persisted=false、未落库、未进入规划/归因/执行，review_pending 仍为 true。"
        if perception_outcome == "INCIDENT" else None
    )
    return {
        "index": index,
        "anchor": anchor,
        "anchors": [stage["batch_id"] for stage in stage_axis],
        "stages": [stage["stage"] for stage in stage_axis],
        "week": stage_axis[-1]["simulated_week"],
        "doc_count": stage_axis[-1]["doc_count"],
        "available": True,
        "perception_outcome": perception_outcome,
        "preview_outcome": preview_outcome,
        "perception_outcome_note": outcome_note,
        "perception_reason": perception["reason"],
        "perception": perception,
        "review_pending": rules.review_pending,
        "incident_created": False,
        "incident_persisted": False,
        "planning_started": False,
        "attribution_started": False,
        "execution_started": False,
        "llm_calls": llm_calls + (watch_llm if watch_metrics else 0),
        "metrics": metrics,
        "watch": watch_rows,
    }


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def build_trend_report(
    shared_db: str | Path,
    manifest_path: str | Path,
    *,
    rules_path: str | Path,
    anchors: Sequence[str] | None = None,
    metric_ids: Sequence[str] = DEFAULT_METRICS,
    watch_metrics: Sequence[str] = DEFAULT_WATCH_METRICS,
    declaration_origin: str = "unspecified",
    generated_at: str | None = None,
) -> dict[str, Any]:
    """只读生成四期语料增长趋势报告（JSON 可序列化 dict）。

    参数
    ----
    shared_db: 共享库或隔离副本路径；只读打开，前后校验 SHA256。
    manifest_path: ``simulation_manifest.json``；用于阶段/文档量/模拟周/实际评测时间核对。
    rules_path: 候选规则 YAML（如 ``config/rules/retrieval_weekly_review.yaml``）；
                仅以 ``preview=True`` 加载，``review_pending`` 时只预览。
    anchors: 默认取 manifest ``stages[].main_batch_id``；自定义时必须按 manifest 顺序。
    metric_ids: 进入趋势结论的指标（默认同域/跨域/多跳三个 recall）。
    watch_metrics: 仅作严格对照的指标（默认 ndcg/recall_summary），不进趋势结论。
    declaration_origin: 声明来源说明（如 ``local_validation_supplement``），写入报告供 A 展示。
    generated_at: 可选固定生成时间（测试复现）；默认当前 UTC。

    绝不写共享库、不创建 Incident、不调用 LLM/Probe；候选规则命中只作为预览状态。
    """
    shared = Path(shared_db).resolve()
    manifest_file = Path(manifest_path).resolve()
    rules_file = Path(rules_path).resolve()
    if not shared.is_file():
        raise TrendInputError(f"共享库不存在: {shared}")
    if not rules_file.is_file():
        raise TrendInputError(f"规则文件不存在: {rules_file}")
    manifest = load_manifest(manifest_file)
    stages = manifest_stages(manifest)
    anchors_list = resolve_anchors(manifest, anchors)
    metric_list = tuple(dict.fromkeys(str(metric) for metric in metric_ids))
    if not metric_list or any(not metric for metric in metric_list):
        raise TrendInputError("metric_ids 必须为非空指标名列表")
    watch_list = tuple(
        metric for metric in dict.fromkeys(str(item) for item in watch_metrics)
        if metric not in metric_list
    )
    try:
        rules = load_ruleset(rules_file, preview=True)
    except ConfigError as exc:
        raise TrendInputError(f"候选规则无法加载: {exc.message}") from exc
    raw_index = _load_raw_index(shared, anchors_list, metric_list)
    manifest_check = _manifest_check(stages, raw_index, metric_list)
    stage_axis = _stage_axis(stages, anchors_list, raw_index, manifest_check)
    shared_sha_before = _sha256_file(shared)
    windows: list[dict[str, Any]] = []
    for index, anchor in enumerate(anchors_list, 1):
        prefix_stages = stage_axis[:index]
        windows.append(_build_window(
            index=index, anchor=anchor, prefix_stages=prefix_stages, rules=rules,
            metric_ids=metric_list, watch_metrics=watch_list, shared_db=shared, raw_index=raw_index,
        ))
    shared_sha_after = _sha256_file(shared)
    if shared_sha_after != shared_sha_before:
        raise TrendInputError("共享库在读取期间发生变化（可能被并发写入）；请重试或使用隔离副本")
    current = windows[-1]
    # ---- 语料增长标识与语义提示 -------------------------------------------------
    current_batch = None
    anchor_points: list[SharedPoint] = []
    if current.get("available"):
        current_batch = load_shared_batch(shared, anchors_list[-1], rules)
        anchor_points = [point for point in current_batch.points if point.run_code == anchors_list[-1]]
        anchor_run_codes = {stage["batch_id"] for stage in stage_axis}
        evidence_buckets: dict[str, dict[str, Any]] = {}
        for point in current_batch.points:
            if point.run_code not in anchor_run_codes or point.metric_id not in metric_list:
                continue
            key = f"{point.run_code}|{point.metric_id}"
            bucket = evidence_buckets.setdefault(key, {
                "index_key": key,
                "run_code": point.run_code,
                "run_id": point.run_id,
                "metric_code": point.metric_id,
                "metric_run_ids": [],
                "evidence_refs": [],
                "scoring_evidence_refs": [],
                "invalid_refs": [],
                "evidence_issue": point.evidence_issue,
                "evidence_query": f"SELECT evidence_code FROM evidence WHERE related_run_id = {point.run_id}",
                "source": "run_metric.caliber_json.scopes[].evidence_refs / scoring_evidence_refs；逐条证据见 evidence 表",
            })
            if point.metric_run_id:
                bucket["metric_run_ids"].append(point.metric_run_id)
            bucket["evidence_refs"].extend(ref for ref in point.evidence_refs if ref not in bucket["evidence_refs"])
            bucket["invalid_refs"].extend(
                ref for ref in point.invalid_evidence_refs if ref not in bucket["invalid_refs"]
            )
        for (run_code, metric_code, _), raw_scope in raw_index["scopes"].items():
            bucket = evidence_buckets.get(f"{run_code}|{metric_code}")
            if bucket is None:
                continue
            for ref in raw_scope.get("scoring_evidence_refs") or []:
                if ref not in bucket["scoring_evidence_refs"]:
                    bucket["scoring_evidence_refs"].append(ref)
        evidence_index = {
            key: {
                **bucket,
                "metric_run_ids": sorted(set(bucket["metric_run_ids"])),
                "refs_total": len(bucket["evidence_refs"]),
            }
            for key, bucket in evidence_buckets.items()
        }
    else:
        evidence_index = {}
    declared_series = [point.comparison_series for point in anchor_points if point.comparison_series]
    declared_invalid = [
        {"metric_id": point.metric_id, "run_code": point.run_code, "issue": point.comparison_series_issue}
        for point in anchor_points if point.comparison_series_issue
    ]
    series_ids = sorted({series.series_id for series in declared_series})
    policies = sorted({series.policy for series in declared_series})
    versions = sorted({series.version for series in declared_series})
    axes = sorted({series.corpus_axis for series in declared_series})
    whitelist: set[str] = set()
    out_of_scope_declared: set[str] = set()
    for series in declared_series:
        whitelist.update(series.effective_metric_ids)
        out_of_scope_declared.update(series.out_of_scope_metric_ids)
    declared_metrics = sorted({point.metric_id for point in anchor_points if point.comparison_series})
    controlled_metrics = [
        entry["metric_id"] for entry in current["metrics"]
        if entry["comparability"]["authorized"]
    ]
    strict_metrics = [metric for metric in metric_list if metric not in controlled_metrics]
    controlled = bool(declared_series) and bool(controlled_metrics)
    corpus_versions = [stage.get("corpus_version") for stage in stage_axis]
    doc_counts = [stage["doc_count"] for stage in stage_axis]
    corpus_changed = len({version for version in corpus_versions if version}) > 1
    first_docs, last_docs = doc_counts[0], doc_counts[-1]
    growth_delta = last_docs - first_docs
    growth_ratio = Decimal(last_docs) / Decimal(first_docs) if first_docs else None
    growth_percent = (Decimal(growth_delta) / Decimal(first_docs) * Decimal(100)) if first_docs else None
    corpus_desc = "、".join(
        f"阶段{stage['stage']} {stage.get('corpus_version')}（{stage['doc_count']}篇）" for stage in stage_axis
    )
    attribution_warning = (
        f"本窗口使用 controlled_corpus_drift；各期真实 corpus 版本和文档量为：{corpus_desc}。"
        "指标变化不能自动归因于模型/检索配置回归，必须结合语料增长轴解释。"
        if controlled else
        "本报告未生效受控语料序列声明：语料/题面/目标线等变化继续按原始指纹严格比较并拒绝，"
        "不产生趋势归因；该报告仅作为严格比较对照。"
    )
    growth = {
        "marker": "controlled_corpus_drift" if declared_series else None,
        "controlled_corpus_drift": controlled,
        "series_id": series_ids[0] if len(series_ids) == 1 else None,
        "series_ids": series_ids,
        "policy": policies[0] if len(policies) == 1 else None,
        "version": versions[0] if len(versions) == 1 else None,
        "corpus_axis": axes[0] if len(axes) == 1 else None,
        "declared_metric_ids": sorted(whitelist),
        "declared_metric_ids_note": "本地允许范围 ∩ 上游声明；仅三项 recall 可受控跨语料比较",
        "local_allowed_metric_ids": sorted(COMPARISON_SERIES_ALLOWED_METRICS),
        "out_of_scope_declared_metric_ids": sorted(out_of_scope_declared),
        "declared_metrics_on_scopes": declared_metrics,
        "declared_metrics_on_scopes_note": "带 comparison_series 声明的 scope 清单；其他指标 scope 可复用同一三项声明，但不因此获得跨语料授权",
        "invalid_declarations": declared_invalid,
        "controlled_metrics": controlled_metrics,
        "strict_metrics": strict_metrics,
        "corpus_changed": corpus_changed,
        "corpus_versions": corpus_versions,
        "doc_counts": doc_counts,
        "doc_growth": {
            "first": first_docs, "last": last_docs, "delta": growth_delta,
            "ratio": float(_round_decimal(growth_ratio, 3)) if growth_ratio is not None else None,
            "ratio_display": _fmt_decimal(growth_ratio, 2, "×") if growth_ratio is not None else None,
            "increase_percent": float(_round_decimal(growth_percent, 2)) if growth_percent is not None else None,
            "increase_percent_display": (
                _fmt_decimal(growth_percent, 2, "%") if growth_percent is not None else None
            ),
        },
        "declaration_origin": declaration_origin,
        "declaration_source": {
            "shared_db": str(shared),
            "origin": declaration_origin,
            "local_validation_supplement": declaration_origin.startswith("local_validation"),
        },
        "causal_attribution": "not_determined",
        "attribution_note": attribution_warning,
        "observation_period": {
            "kind": "simulated_week",
            "formal_observation_period": False,
            "note": (
                "模拟周仅用于四期语料增长验证，不计入正式收益观察；实际评测时间见 "
                "stages[].actual_eval_started_at/finished_at。"
            ),
        },
    }
    # ---- 窗口矩阵与逐期摘要 ------------------------------------------------------
    window_matrix: list[dict[str, Any]] = []
    state_matrix: dict[str, dict[str, str]] = {metric: {} for metric in metric_list}
    for window in windows:
        row_metrics: dict[str, Any] = {}
        for entry in window["metrics"]:
            metric = entry["metric_id"]
            state_matrix.setdefault(metric, {})[str(window["index"])] = entry["state"]
            row_metrics[metric] = {
                "state": entry["state"],
                "state_label": entry["state_label"],
                "trend": entry["trend"]["code"],
                "trend_label": entry["trend"]["label"],
                "window_trend": entry["window_trend"]["code"],
                "window_trend_label": entry["window_trend"]["label"],
                "current_value": entry["current"]["value"] if entry["current"] else None,
                "current_value_display": entry["current"]["value_display"] if entry["current"] else None,
                "delta_prev_pp": entry["delta_prev_pp"],
                "delta_first_pp": entry["delta_first_pp"],
                "window_delta_pp": entry["window_delta_pp"],
                "required_periods": entry["required_periods"],
            }
        window_matrix.append({
            "window": window["index"],
            "label": f"{window['index']}期",
            "anchor": window["anchor"],
            "week": window["week"],
            "doc_count": window["doc_count"],
            "perception_outcome": window["perception_outcome"],
            "preview_outcome": window.get("preview_outcome"),
            "metrics": row_metrics,
        })
    watch_by_metric: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for window in windows:
        for item in window.get("watch", []):
            watch_by_metric[item["metric_id"]].append({
                "window": window["index"], "anchor": window["anchor"], **item,
            })
    other_metrics = {
        "note": (
            "watch_only：未列入 comparison_series.metric_ids 授权白名单或未进入趋势结论的指标，"
            "仅按严格可比性/原状态如实展示；不参与趋势结论与候选命中统计。"
        ),
        "metrics": [
            {
                "metric_id": metric, "label": METRIC_LABELS.get(metric, metric), "role": "watch_only",
                "windows": watch_by_metric.get(metric, []),
            }
            for metric in watch_list
        ],
    }
    local_supplement = declaration_origin.startswith("local_validation")
    disclaimers = [
        "只读预览：不创建/持久化 Incident、不启动规划/归因/执行、不调用 LLM/Probe、不写远端；"
        "候选规则 review_pending 仅作预览求值。",
        (
            "comparison_series 声明仅在隔离副本中按提案补写，属本地验证补充，非评测侧正式写入；"
            "原始共享库未修改，分数、真实 corpus/题集指纹、目标线与证据未改动。"
            if local_supplement else
            "本报告直接读取给定共享库；comparison_series 来源以报告 source.origin 标注为准。"
        ),
        "受控序列只表示允许跨语料版本观察同题卷指标，不表示指标下降是模型/检索配置退化；"
        "不得仅凭下降趋势自动归因。",
        "模拟周（如 2026-10-05/12/19/26）仅用于四期验证，不计入正式收益观察；"
        "actual_eval_started_at/finished_at 才是实际评测时间。",
    ]
    report: dict[str, Any] = {
        "schema": TREND_SCHEMA,
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": "openkb_eval.evolve.corpus_trend.build_trend_report",
        "read_only": True,
        "preview_only": True,
        "review_pending": rules.review_pending,
        "incident_created": False,
        "incident_persisted": False,
        "planning_started": False,
        "attribution_started": False,
        "execution_started": False,
        "llm_calls": sum(window.get("llm_calls", 0) for window in windows),
        "write_operations": 0,
        "source": {
            "shared_db": str(shared),
            "shared_db_sha256": shared_sha_before,
            "shared_db_unchanged": True,
            "manifest": str(manifest_file),
            "manifest_sha256": _sha256_file(manifest_file),
            "rules": str(rules_file),
            "rules_sha256": rules.file_sha256,
            "declaration_origin": declaration_origin,
            "local_validation_supplement": local_supplement,
            "read_only": True,
        },
        "rules": _rules_summary(rules, rules_file),
        "manifest": {
            "path": str(manifest_file),
            "description": manifest.get("description"),
            "target_system": manifest.get("target_system"),
            "adapter": manifest.get("adapter"),
            "dataset": manifest.get("dataset"),
            "question_dataset_version": manifest.get("question_dataset_version"),
            "dates_note": manifest.get("dates_note"),
        },
        "manifest_check": manifest_check,
        "declaration": {
            "origin": declaration_origin,
            "local_validation_supplement": local_supplement,
            "note": (
                "本地验证补充声明：仅在隔离副本按《语料增长趋势可比性方案》补写，"
                "非评测侧正式写入，原始共享库未修改。"
                if local_supplement else
                "报告直接读取给定共享库；未额外补写任何声明。"
            ),
        },
        "growth": growth,
        "stages": stage_axis,
        "current": {
            "window": current["index"],
            "anchor": current["anchor"],
            "stages": current["stages"],
            "week": current["week"],
            "doc_count": current["doc_count"],
            "perception_outcome": current["perception_outcome"],
            "metrics": current["metrics"],
        },
        "windows": windows,
        "window_matrix": window_matrix,
        "state_matrix": state_matrix,
        "evidence_index": evidence_index,
        "other_metrics": other_metrics,
        "state_legend": STATE_LABELS,
        "trend_legend": TREND_LABELS,
        "rounding_policy": ROUNDING_POLICY,
        "disclaimers": disclaimers,
        "a_consumer": {
            "schema": TREND_SCHEMA,
            "primary_view": "current.metrics[]（最终一期；每项含 current/previous/first、delta_*、rule_window、state）",
            "incremental_view": "windows[]（逐次 1..N 期；每项 metrics[] 为当时视图）",
            "matrix_view": "window_matrix[] / state_matrix（指标×窗口状态）",
            "growth_marker": "growth.controlled_corpus_drift / growth.series_id / growth.corpus_axis / growth.doc_counts",
            "candidate_rule_state": "state == 'candidate_matched' 且 review_pending == true；禁止自动建单/归因/执行",
            "rounding": "原始字段 *_unrounded / value / ci.*；显示字段 *_display 已按 ROUND_HALF_UP 舍入",
            "evidence": "periods[].evidence.index_key → evidence_index[key].evidence_refs（完整有效引用）；raw_locator 给数据库/表/行定位",
        },
    }
    return report


def query_corpus_trend(
    shared_db: str | Path, manifest_path: str | Path, *, rules_path: str | Path,
    anchors: Sequence[str] | None = None, metric_ids: Sequence[str] = DEFAULT_METRICS,
) -> dict[str, Any]:
    """轻量查询别名：返回与 :func:`build_trend_report` 相同的只读报告 dict。"""
    return build_trend_report(
        shared_db, manifest_path, rules_path=rules_path, anchors=anchors, metric_ids=metric_ids,
    )


__all__ = [
    "DEFAULT_CORPUS_AXIS",
    "DEFAULT_METRICS",
    "DEFAULT_SERIES_ID",
    "DEFAULT_WATCH_METRICS",
    "METRIC_LABELS",
    "ROUNDING_POLICY",
    "STATE_LABELS",
    "TREND_LABELS",
    "TREND_SCHEMA",
    "TrendInputError",
    "build_declaration",
    "build_trend_report",
    "load_manifest",
    "manifest_stages",
    "prepare_validation_copy",
    "query_corpus_trend",
    "resolve_anchors",
]
