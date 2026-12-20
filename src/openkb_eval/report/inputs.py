"""只在受信任的交付目录内读取按批次、题库版本和系统标识关联的报告材料。"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from statistics import quantiles
from typing import Any

Row = dict[str, Any]


def default_input_dir() -> Path:
    """默认的材料目录；可用 OPENKB_EVAL_REPORT_INPUT_DIR 覆盖或显式置空关闭。"""
    env_root = os.getenv("OPENKB_EVAL_ROOT")
    root = Path(env_root).resolve() if env_root else Path(__file__).resolve().parents[3]
    return root / "eval" / "report_inputs"


def records(group: str) -> list[Row]:
    configured = os.getenv("OPENKB_EVAL_REPORT_INPUT_DIR")
    if configured is None:
        root = default_input_dir().resolve()
        if not root.is_dir():
            return []
    elif not configured.strip():
        return []
    else:
        root = Path(configured).resolve()
        if not root.is_dir():
            raise ValueError("报告交付目录不存在")
    result = []
    for path in sorted((root / group).glob("*.json")):
        if not path.resolve().is_relative_to(root):
            raise ValueError("交付文件必须在报告目录内")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"{path.name} 应为 JSON 对象")
        result.append(data)
    return result


def unique(rows: list[Row], keys: tuple[str, ...]) -> dict[tuple[str, ...], Row]:
    index = {}
    for r in rows:
        if any(not isinstance(r.get(k), str) or not r[k].strip() for k in keys):
            raise ValueError(f"交付材料缺标识 {keys}")
        key = tuple(r[k] for k in keys)
        if key in index:
            raise ValueError(f"交付材料标识重复 {keys}")
        index[key] = r
    return index


def count(v: Any) -> int:
    if type(v) is not int or v < 0:
        raise ValueError("计数须为非负整数")
    return int(v)


def datasets(metrics: list[Row], track: str, start: datetime, end: datetime) -> Row:
    index = unique(records("datasets"), ("track", "dataset_id", "version"))
    selected = sorted(
        {(track, d["dataset_id"], d["version"]) for r in metrics for d in r["datasets"]}
    )
    changes: dict[tuple[str, str], Row] = {}
    versions = []
    metadata_missing: list[Row] = []
    for key in selected:
        if key not in index:
            continue
        meta = index[key]
        if not isinstance(meta.get("changelog"), list) or not isinstance(
            meta.get("iaa_record", {}), dict
        ):
            raise ValueError("题库元数据必须包含 changelog，iaa_record 须为对象")
        for field in meta.get("metadata_missing") or []:
            metadata_missing.append({
                "dataset_id": key[1], "version": key[2], "field": str(field),
            })
        kapp = meta.get("iaa_record", {}).get("kappa")
        if kapp is not None and (type(kapp) not in (int, float) or not -1 <= kapp <= 1):
            raise ValueError("标注一致性 κ 超出范围")
        versions.append(dict(dataset_id=key[1], version=key[2], iaa_kappa=kapp))
        for entry in meta.get("changelog", []):
            if not isinstance(entry, dict) or any(
                not isinstance(entry.get(k), str) or not entry[k]
                for k in ("date", "version", "type")
            ):
                raise ValueError("变更记录缺少日期、版本或类型")
            day = datetime.strptime(entry["date"], "%Y-%m-%d").date()
            if not start.date() <= day < end.date():
                continue
            item = dict(
                dataset_id=key[1],
                date=entry["date"],
                type=entry["type"],
                version=entry["version"],
                **{k: count(entry.get(k)) for k in ("added", "retired", "revised")},
            )
            if item["type"] not in ("patch", "minor", "major"):
                raise ValueError("题库变更类型未知")
            k = (key[1], item["version"])
            if k in changes and changes[k] != item:
                raise ValueError("同版本题库变更记录不一致")
            changes[k] = item
    if not versions:
        return {
            "missing_dataset_records": [dict(dataset_id=k[1], version=k[2]) for k in selected],
            "metadata_missing": metadata_missing,
        }
    # 同一条变更可能同时出现在多个版本的累积 changelog 中。
    logs = list(changes.values())
    totals = {k: sum(x[k] for x in logs) for k in ("added", "retired", "revised")}
    ratios = []
    for name in sorted({v["dataset_id"] for v in versions}):
        history = [x for x in logs if x["dataset_id"] == name]
        patches = [x for x in history if x["type"] == "patch"]
        sizes = {
            count(index[track, name, x["version"]]["total_count"])
            for x in patches
            if (track, name, x["version"]) in index
            and "total_count" in index[track, name, x["version"]]
        }
        size = next(iter(sizes)) if len(sizes) == 1 else None
        replaced = sum(x["retired"] for x in patches)
        ratio = None
        partial = any(k[1] == name and k not in index for k in selected)
        if not partial and not patches:
            ratio = 0.0
        elif (
            not partial
            and size
            and all(x["added"] == x["retired"] for x in patches)
            and not any(x["type"] != "patch" for x in history)
        ):
            ratio = replaced / size
        ratios.append(
            dict(
                dataset_id=name,
                replaced=replaced,
                total_count=size,
                ratio=ratio,
                reason=None if ratio is not None else "缺完整版本、题量或周期内发生不等量变更",
                monthly_limit_exceeded=ratio > 0.2
                if ratio is not None
                and start.day == 1
                and end.day == 1
                and (end - start).days <= 31
                else None,
            )
        )
    return dict(
        changelog=logs,
        dataset_records=versions,
        missing_dataset_records=[
            dict(dataset_id=k[1], version=k[2]) for k in selected if k not in index
        ],
        change_totals=totals,
        refresh_by_dataset=ratios,
        refresh_ratio=ratios[0]["ratio"] if len(ratios) == 1 else None,
        iaa_kappa=versions[0]["iaa_kappa"] if len(versions) == 1 else None,
        metadata_missing=metadata_missing,
    )


def collect(
    kind: str,
    runs: list[Row],
    metrics: list[Row],
    start: datetime,
    end: datetime,
    batches: dict[str, Row],
) -> Row:
    scope = runs[0]["scope"]
    supplied: Row = {}
    if kind in ("R2", "R3", "R4"):
        supplied.update(datasets(metrics, scope.get("track"), start, end))
    if batches:
        supplied["agent_revisions"] = {k: v["revision"] for k, v in batches.items()}
    for run in runs:
        if run["batch_id"] not in batches:
            continue
        b = batches[run["batch_id"]]["material"]
        if b.get("task_id", run["scope"]["task_id"]) != run["scope"]["task_id"]:
            raise ValueError("批次和任务不匹配")
        supplied.setdefault("input_batches", []).append(run["batch_id"])
        if "judge_health" in b:
            if not isinstance(b["judge_health"], str) or not b["judge_health"].strip():
                raise ValueError("裁判状态需为非空字符串")
            supplied.setdefault("judge_health", {})[run["batch_id"]] = b["judge_health"]
        if kind == "R5":
            for key in ("verification_plan", "verification_result"):
                if b.get(key) is not None and not isinstance(b[key], dict):
                    raise ValueError("复测计划和结果须为对象")
            for k in ("root_causes", "verification_plan", "verification_result"):
                if k in b:
                    supplied[k] = b[k]
            if "weeks" in b:
                supplied["weeks"] = b["weeks"]
        for k in {
            "R2": ("suggestions",),
            "R3": ("change_request_refs",),
            "R5": ("suggestions",),
        }.get(kind, ()):
            if k not in b:
                continue
            if not isinstance(b[k], list):
                raise ValueError(f"{k} 必须为数组")
            for v in b[k]:
                if k == "change_request_refs" and (
                    not isinstance(v, dict) or not v.get("id") or not v.get("status")
                ):
                    raise ValueError("进化提案缺编号或审议状态")
                if v not in supplied.setdefault(k, []):
                    supplied[k].append(v)
    systems = unique(records("systems"), ("tested_system", "adapter_id"))
    system = systems.get((scope["tested_system"], scope["adapter_id"]), {})
    for field in ("system_version", "access_mode", "sla_ms"):
        if field in system:
            supplied[field] = system[field]
    for field in system.get("metadata_missing") or []:
        supplied.setdefault("metadata_missing", []).append({
            "tested_system": scope["tested_system"],
            "adapter_id": scope["adapter_id"],
            "field": str(field),
        })
    if kind == "R4":
        months = []
        by_month = system.get("confirmed_incidents_by_month", {})
        if not isinstance(by_month, dict):
            raise ValueError("安全事件按月提供")
        for month in range(start.month, start.month + 3):
            date = f"{start.year}-{month:02d}"
            months.append(
                dict(month=date, count=count(by_month[date]) if date in by_month else None)
            )
        supplied["incident_months"] = months
    return supplied


def timing(runs: list[Row], probe: str) -> Row:
    samples: list[int] = []
    cold = 0
    missing = 0
    seen = set()
    for run in runs:
        for e in run.get("evidence", []):
            if e["probe"] != probe or e["evidence_id"] in seen:
                continue
            seen.add(e["evidence_id"])
            meta = e.get("metadata") or {}
            if meta.get("cold_start") is True:
                cold += 1
                continue
            ms = meta.get("latency_ms", (meta.get("response") or {}).get("latency_ms"))
            if type(ms) is int and ms >= 0:
                samples.append(ms)
            else:
                missing += 1
    # §3.2.7 允许等效分位数。对已归档样本直接排序并线性插值。
    p = round(quantiles(samples, n=100, method="inclusive")[94], 3) if len(samples) >= 30 else None
    return dict(
        count=len(samples),
        cold_starts=cold,
        missing=missing,
        p95_ms=p,
        reason="有效调用不足 30 次" if p is None else None,
    )


def performance(current: list[Row], previous: list[Row], sla: Row) -> Row:
    if not isinstance(sla, dict):
        raise ValueError("sla_ms 应为对象")
    result = {}
    for probe in ("query", "retrieve"):
        now = timing(current, probe)
        old = timing(previous, probe)
        limit = sla.get(probe)
        if limit is not None and (type(limit) not in (int, float) or not 0 < limit < float("inf")):
            raise ValueError("SLA 必须是正数")
        value = now["p95_ms"]
        before = old["p95_ms"]
        now.update(
            previous_ms=before,
            change_percent=round((value / before - 1) * 100, 2)
            if value is not None and before
            else None,
            sla_ms=limit,
            exceeded=value > limit if limit is not None and value is not None else None,
        )
        result[probe] = now
    return result
