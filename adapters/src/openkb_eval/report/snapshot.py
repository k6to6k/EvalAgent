"""指标快照：把一次 RUN 摊平成智能体可读的 `SNAP-…` 时序。

设计 v1.3 §7.5.1 的 `metric_snapshot` 是 EvalAgent 感知阶段唯一的指标数据源。
这里不做任何重算：`point / ci / light / target` 全部原样取 RUN 里的值，只补
`snapshot_id / run_at / dataset_version` 这类便于对齐的索引字段。

两类来源：

    * `runs`  —— `eval/runs/RUN-*.json`（指标引擎，M1-xx，带灯与目标线）
    * `bench` —— `eval/benchmarks/bench_*.json`（公共基线集，`B:<指标名>`，无灯无目标）

水位规则（连续下滑、转红）只对 `runs` 来源有意义；`bench` 来源用于"同一基线集
跨系统/跨版本"的趋势，不参与红黄灯判定。两者在记录里用 `source` 显式区分，
不混算。

存储：`<home>/snapshots/<kb>.jsonl`，一行一条，只追加；重复导出同一
`(run_id, metric_id)` 会跳过（`--force` 可强制追加，仍由调用方负责去重）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..agent import paths

SCHEMA_VERSION = "1.0"
_ID_PREFIX = "SNAP"
_SLUG = re.compile(r"[^A-Za-z0-9_.@:-]+")


# ---------------------------------------------------------------- 时间
def _iso(value: Any) -> str | None:
    """任何 ISO 8601 / 无时区时间 → 带时区字符串；解析不了返回 None。"""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.isoformat(timespec="seconds")


def _sort_key(row: dict) -> datetime:
    dt = paths.parse_ts(row.get("run_at") or row.get("created_at"))
    return dt or datetime.min.replace(tzinfo=timezone.utc)


def _dataset_version(dataset: dict) -> str:
    name = str(dataset.get("name") or "local")
    version = str(dataset.get("version") or "0")
    fingerprint = str(dataset.get("qrels_sha256") or dataset.get("sha256") or "")
    return f"{name}@{version}+{fingerprint[:8]}"


def _slug(text: str) -> str:
    return _SLUG.sub("-", str(text)).strip("-") or "metric"


# ---------------------------------------------------------------- RUN → 快照
def snapshots_from_run(run: dict, *, source_file: str = "", window: str = "run",
                       created_at: str | None = None) -> list[dict]:
    """一条 RUN（`eval/runs/RUN-*.json`）→ 每个指标一条快照。数值不改。"""
    kb = str((run.get("kb") or {}).get("name") or "")
    dataset = run.get("dataset") if isinstance(run.get("dataset"), dict) else {}
    system = run.get("system") if isinstance(run.get("system"), dict) else {}
    versions = run.get("versions") if isinstance(run.get("versions"), dict) else {}
    run_id = str(run.get("run_id") or "")
    run_at = _iso(run.get("created_at")) or paths.now_iso()
    stamp = _iso(created_at) or paths.now_iso()
    rows: list[dict] = []
    for item in run.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        metric_id = str(item.get("mid") or "")
        if not metric_id:
            continue
        ci = item.get("ci") if isinstance(item.get("ci"), dict) else {}
        rows.append({
            "schema_version": SCHEMA_VERSION,
            "snapshot_id": "",  # 由 export 统一分配
            "run_id": run_id,
            "kb": kb,
            "source": "runs",
            "metric_id": metric_id,
            "metric_name": str(item.get("name") or ""),
            "tier": str(item.get("tier") or ""),
            "point": item.get("value"),
            "ci_lower": ci.get("low"),
            "ci_upper": ci.get("high"),
            "interval_method": ci.get("method"),
            "sample_size": int(item.get("n") or 0),
            "target": item.get("target"),
            "direction": item.get("direction"),
            "light": item.get("light"),
            "light_reason": item.get("light_reason"),
            "na_reason": item.get("na_reason"),
            "window": window,
            "run_at": run_at,
            "created_at": stamp,
            "dataset_version": _dataset_version(dataset),
            "dataset": {
                "name": dataset.get("name"),
                "version": dataset.get("version"),
                "sha256": dataset.get("sha256"),
                "qrels_sha256": dataset.get("qrels_sha256"),
                "n": dataset.get("n"),
                "path": dataset.get("path"),
            },
            "system": {
                "name": system.get("name"),
                "adapter": system.get("adapter"),
                "retriever": system.get("retriever"),
                "answer_mode": system.get("answer_mode"),
                "k": system.get("k"),
                "k_map": system.get("k_map"),
            },
            "versions": dict(versions),
            "source_file": source_file,
        })
    return rows


def snapshots_from_bench(report: dict, *, source_file: str = "", window: str = "run",
                         created_at: str | None = None) -> list[dict]:
    """公共基线集报告 → 快照；`metric_id` 用 `B:<指标名>`，不参与灯规则。"""
    system = report.get("system") if isinstance(report.get("system"), dict) else {}
    bench = report.get("benchmark") if isinstance(report.get("benchmark"), dict) else {}
    run = report.get("run") if isinstance(report.get("run"), dict) else {}
    kb = str(system.get("kb") or "")
    stem = Path(source_file).stem if source_file else "bench"
    run_id = f"BENCH-{stem}"
    run_at = _iso(run.get("started_at")) or paths.now_iso()
    stamp = _iso(created_at) or paths.now_iso()
    dataset_version = f"{bench.get('name') or 'bench'}@{bench.get('version') or '0'}+" \
                      f"{str(bench.get('qrels_sha256') or bench.get('corpus_sha256') or '')[:8]}"
    rows: list[dict] = []
    for name, item in (report.get("metrics") or {}).items():
        if not isinstance(item, dict):
            continue
        ci = item.get("ci") if isinstance(item.get("ci"), dict) else {}
        rows.append({
            "schema_version": SCHEMA_VERSION,
            "snapshot_id": "",
            "run_id": run_id,
            "kb": kb,
            "source": "bench",
            "metric_id": f"B:{_slug(name)}",
            "metric_name": str(name),
            "tier": "bench",
            "point": item.get("value"),
            "ci_lower": ci.get("low"),
            "ci_upper": ci.get("high"),
            "interval_method": ci.get("method"),
            "sample_size": int(item.get("n") or 0),
            "target": None,
            "direction": None,
            "light": None,
            "light_reason": None,
            "na_reason": None,
            "window": window,
            "run_at": run_at,
            "created_at": stamp,
            "dataset_version": dataset_version,
            "dataset": {
                "name": bench.get("name"),
                "version": bench.get("version"),
                "corpus_sha256": bench.get("corpus_sha256"),
                "qrels_sha256": bench.get("qrels_sha256"),
                "query_count": bench.get("query_count"),
            },
            "system": {
                "name": system.get("label") or system.get("adapter"),
                "adapter": system.get("adapter"),
                "base_url": system.get("base_url"),
                "kb": kb,
                "retriever": system.get("retriever"),
                "k": system.get("k"),
            },
            "versions": {},
            "source_file": source_file,
        })
    return rows


# ---------------------------------------------------------------- 导出
def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def export(runs_dir: str | Path = "eval/runs", *, home: str | Path | None = None,
           source: str = "runs", kb: str = "", force: bool = False,
           window: str = "run") -> dict:
    """把 RUN/基线报告转成快照并追加到 `<home>/snapshots/<kb>.jsonl`。

    `source`：`runs` / `bench` / `all`。返回导出与跳过计数，便于 CLI 与测试断言。
    """
    root = Path(runs_dir)
    if source not in {"runs", "bench", "all"}:
        raise ValueError(f"未知来源 {source!r}，允许 runs / bench / all")
    wanted: list[tuple[str, list[Path]]] = []
    if source in {"runs", "all"}:
        wanted.append(("runs", sorted(root.glob("RUN-*.json")) if root.is_dir() else []))
    if source in {"bench", "all"}:
        wanted.append(("bench", sorted(root.glob("bench_*.json")) if root.is_dir() else []))

    buckets: dict[str, list[dict]] = {}
    errors: list[dict] = []
    for kind, files in wanted:
        for path in files:
            data = _load(path)
            if data is None:
                errors.append({"file": str(path), "error": "不是合法 JSON 对象"})
                continue
            entry = (snapshots_from_run(data, source_file=str(path), window=window)
                     if kind == "runs" and isinstance(data.get("metrics"), list)
                     else snapshots_from_bench(data, source_file=str(path), window=window)
                     if kind == "bench" and isinstance(data.get("metrics"), dict)
                     else [])
            if not entry:
                errors.append({"file": str(path), "error": "没有可导出的指标（格式不符或指标为空）"})
                continue
            if kb and entry[0].get("kb") != kb:
                continue
            name = str(entry[0].get("kb") or "")
            if not name:
                errors.append({"file": str(path), "error": "记录里没有知识库名（kb）"})
                continue
            buckets.setdefault(name, []).extend(entry)

    exported = skipped = 0
    by_kb: dict[str, int] = {}
    written: list[str] = []
    for name, rows in sorted(buckets.items()):
        path = paths.snapshots_dir(home) / f"{name}.jsonl"
        existing_rows = paths.read_jsonl(path)
        existing = {(row.get("run_id"), row.get("metric_id"))
                    for row in existing_rows}
        # 同一天内已有编号从文件里接着往下排；不要边写边数（同一批会撞号）。
        counters: dict[str, int] = {}
        for row in existing_rows:
            match = re.match(r"^SNAP-(\d{8})-(\d+)$", str(row.get("snapshot_id") or ""))
            if match:
                day, seq = match.group(1), int(match.group(2))
                counters[day] = max(counters.get(day, 0), seq)
        fresh: list[dict] = []
        for row in rows:
            key = (row.get("run_id"), row.get("metric_id"))
            if not force and key in existing:
                skipped += 1
                continue
            row["created_at"] = row.get("created_at") or paths.now_iso()
            day = str(row["created_at"])[:10].replace("-", "")
            counters[day] = counters.get(day, 0) + 1
            row["snapshot_id"] = f"{_ID_PREFIX}-{day}-{counters[day]:04d}"
            fresh.append(row)
        if fresh:
            paths.ensure_dir(path.parent)
            for row in fresh:
                paths.append_jsonl(path, row)
                exported += 1
            by_kb[name] = by_kb.get(name, 0) + len(fresh)
            written.append(str(path))
    return {
        "home": str(paths.home_dir(home)).replace("\\", "/"),
        "source": source,
        "runs_dir": str(root).replace("\\", "/"),
        "exported": exported,
        "skipped_existing": skipped,
        "by_kb": by_kb,
        "paths": written,
        "errors": errors,
    }


# ---------------------------------------------------------------- 读
def read(kb: str, *, home: str | Path | None = None, metric_id: str = "",
         since: str = "", limit: int = 200, source: str = "") -> list[dict]:
    """读快照（新 → 旧）。`since` 含边界；`limit<=0` 返回全部。"""
    path = paths.snapshots_dir(home) / f"{kb}.jsonl"
    cutoff = paths.parse_ts(since) if since else None
    rows: list[dict] = []
    for row in paths.read_jsonl(path):
        if metric_id and row.get("metric_id") != metric_id:
            continue
        if source and row.get("source") != source:
            continue
        if cutoff is not None:
            at = paths.parse_ts(row.get("run_at"))
            if at is None or at < cutoff:
                continue
        rows.append(row)
    rows.sort(key=_sort_key, reverse=True)
    return rows if limit <= 0 else rows[:max(1, int(limit))]


def series(kb: str, metric_id: str, *, home: str | Path | None = None,
           limit: int = 0) -> list[dict]:
    """单指标时序（旧 → 新）。`limit>0` 时取最近 N 条。"""
    rows = read(kb, home=home, metric_id=metric_id, limit=0)
    rows.reverse()
    return rows[-limit:] if limit and limit > 0 else rows


def trend(kb: str, metric_id: str, *, home: str | Path | None = None) -> dict:
    """单指标趋势：最新值、与上一次的差、连续变差次数、灯序列。

    "变差"按指标方向判：`>=` 型下降是变差，`<=` 型上升是变差。N/A 快照不参与。
    """
    rows = series(kb, metric_id, home=home)
    scored = [r for r in rows if r.get("point") is not None]
    latest = scored[-1] if scored else None
    previous = scored[-2] if len(scored) > 1 else None
    direction = str((latest or {}).get("direction") or ">=")
    worse = "down" if direction != "<=" else "up"

    declines = 0
    for i in range(len(scored) - 1, 0, -1):
        newer, older = scored[i].get("point"), scored[i - 1].get("point")
        changed = (newer < older) if worse == "down" else (newer > older)
        if not changed:
            break
        declines += 1

    delta = None
    if latest is not None and previous is not None:
        delta = round(float(latest["point"]) - float(previous["point"]), 6)
    step = ("flat" if delta == 0 else ("up" if (delta or 0) > 0 else "down")) if delta is not None else None
    # 折线图用的时序点（旧 → 新）。只带画图要的字段，避免把整份 SNAP 塞进响应。
    chart_series = [
        {
            "run_id": r.get("run_id"),
            "run_at": r.get("run_at"),
            "point": r.get("point"),
            "light": r.get("light"),
            "sample_size": r.get("sample_size"),
            "ci_lower": r.get("ci_lower"),
            "ci_upper": r.get("ci_upper"),
        }
        for r in scored
    ]
    return {
        "kb": kb,
        "metric_id": metric_id,
        "metric_name": (latest or {}).get("metric_name") or "",
        "available": bool(scored),
        "n": len(scored),
        "latest": latest,
        "previous": previous,
        "delta": delta,
        "last_step": step,
        "worse_direction": worse,
        "consecutive_declines": declines,
        "series": chart_series,
        "lights": [{"run_at": r.get("run_at"), "light": r.get("light")}
                   for r in scored[-10:]],
        "target": (latest or {}).get("target"),
        "direction": (latest or {}).get("direction"),
        "na_reason": (latest or {}).get("na_reason"),
        "window": (latest or {}).get("window"),
    }


def kbs(home: str | Path | None = None) -> list[str]:
    root = paths.snapshots_dir(home)
    if not root.is_dir():
        return []
    return sorted(p.stem for p in root.glob("*.jsonl"))


def metric_ids(kb: str, *, home: str | Path | None = None) -> list[str]:
    return sorted({str(row.get("metric_id")) for row in
                   paths.read_jsonl(paths.snapshots_dir(home) / f"{kb}.jsonl")
                   if row.get("metric_id")})
