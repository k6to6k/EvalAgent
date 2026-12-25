"""指标变化日志：知识库写入新知识之后，指标到底变没变、变了多少。

这是**评测端**的文件，不是被测系统的 `audit.changelog`：

    eval/metrics/<kb>.jsonl      一行一条 MCH-YYYYMMDD-NNNN 记录

写入时机：每次 `bench run` 写完报告之后，和同 (kb, adapter, benchmark 名称+版本) 的
上一次 RUN 对比，把指标差值与窗口内被测系统的变更事件（build / 注入 / 回滚 / 配置变更等）
写进同一条记录。指标没变、窗口内也没有变更时不写，避免给 Agent 制造噪音。

对齐键（EvalAgent 用）：
  * 语料：`benchmark.corpus_sha256` / `before.run_at`
  * 题集：`benchmark.name` + `benchmark.version` + `benchmark.qrels_sha256`
  * 评测：`run`（本次）/ `before`（上次）
  * 变更：`writes[].event_id`（来自被测系统 changelog，ephemeral 的注入请排除）

环境变量：
  OPENKB_METRIC_LOG_DIR   覆盖日志目录（测试用）
  OPENKB_CHANGELOG_DIR    被测系统 changelog 目录（默认 eval/changelog）
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

EVENT_PREFIX = "MCH"
# 真正"写了知识"的事件：build 重建、文档增删、测试注入/回滚。config/embedding 也算变更证据。
WRITE_OPS = frozenset({
    "build", "dataset_switch", "embedding_change", "config_snapshot", "export",
    "inject", "inject_rejected", "rollback", "rollback_residual",
    "doc_add", "doc_update", "doc_delete",
})


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _parse(ts: Any) -> datetime | None:
    """ISO 8601 → aware datetime。不同时区偏移的字符串不能按字典序比大小。"""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# 公开别名：智能体接口/看板等外部模块需要同一套时间比较口径
parse_ts = _parse


def _metrics(result: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for name, item in (result.get("metrics") or {}).items():
        if not isinstance(item, dict):
            continue
        out[name] = {"value": item.get("value"), "n": item.get("n"), "ci": item.get("ci")}
    return out


def _delta(before: dict[str, dict], after: dict[str, dict]) -> dict[str, float]:
    delta: dict[str, float] = {}
    for name, item in after.items():
        old = (before.get(name) or {}).get("value")
        new = item.get("value")
        if old is None or new is None:
            continue
        diff = round(float(new) - float(old), 6)
        if diff:
            delta[name] = diff
    return delta


def _same_system(before: dict, after: dict) -> bool:
    a, b = before.get("system") or {}, after.get("system") or {}
    if (a.get("kb") or "") != (b.get("kb") or ""):
        return False
    return (a.get("adapter") or "") == (b.get("adapter") or "")


def _same_bench(before: dict, after: dict) -> bool:
    a, b = before.get("benchmark") or {}, after.get("benchmark") or {}
    return (a.get("name"), a.get("version")) == (b.get("name"), b.get("version"))


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("metrics"), dict) else None


def find_previous(result: dict, out_dir: str | Path) -> tuple[dict, Path] | None:
    """同 (kb, adapter, benchmark 名称+版本) 的上一次 RUN；按 run.started_at 取最近一次。"""
    current = _parse((result.get("run") or {}).get("started_at"))
    if current is None:
        return None
    best: tuple[datetime, dict, Path] | None = None
    for path in sorted(Path(out_dir).glob("bench_*.json")):
        data = _load(path)
        if data is None or not _same_bench(data, result) or not _same_system(data, result):
            continue
        started = _parse((data.get("run") or {}).get("started_at"))
        if started is None or started >= current:  # 本次自己与更新的都不算"上一次"
            continue
        if best is None or started > best[0]:
            best = (started, data, path)
    return (best[1], best[2]) if best else None


def _changelog_dir() -> Path:
    env = os.environ.get("OPENKB_CHANGELOG_DIR")
    return Path(env) if env else Path("eval") / "changelog"


def writes_between(kb: str, since: str, until: str, *, limit: int = 200) -> list[dict]:
    """被测系统 changelog 里时间窗口 (since, until] 的事件；读不到文件就是空列表。"""
    path = _changelog_dir() / f"{kb}.jsonl"
    if not kb or not path.is_file():
        return []
    lo, hi = _parse(since), _parse(until)
    if lo is None or hi is None:
        return []
    events: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        at = _parse(event.get("at"))
        if at is None or not (lo < at <= hi):
            continue
        op = str(event.get("op") or "")
        if op not in WRITE_OPS:
            continue
        item = {"event_id": event.get("event_id", ""), "at": str(event.get("at") or ""),
                "op": op, "detail": str(event.get("detail") or "")[:200]}
        if event.get("ephemeral"):
            item["ephemeral"] = True
        events.append(item)
    events.sort(key=lambda e: str(e["at"]), reverse=True)
    return events[:limit]


def log_dir_for(out_dir: str | Path) -> Path:
    env = os.environ.get("OPENKB_METRIC_LOG_DIR")
    if env:
        return Path(env)
    return Path(out_dir).parent / "metrics"


def _next_id(path: Path, day: str) -> str:
    prefix = f"{EVENT_PREFIX}-{day}-"
    count = 0
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if prefix in line:
                    count += 1
        except OSError:
            count = 0
    return f"{prefix}{count + 1:04d}"


def record_change(result: dict, out_dir: str | Path) -> dict | None:
    """对比上一次 RUN，写一条指标变化记录；没有基线/没变化时返回 None。"""
    system = result.get("system") or {}
    kb = str(system.get("kb") or "")
    if not kb:
        return None
    run = result.get("run") or {}
    if str(run.get("status") or "") not in {"ok", "partial"}:
        return None
    previous = find_previous(result, out_dir)
    if previous is None:
        return None
    before, before_path = previous
    before_metrics = _metrics(before)
    after_metrics = _metrics(result)
    delta = _delta(before_metrics, after_metrics)
    before_at = str((before.get("run") or {}).get("started_at") or "")
    after_at = str(run.get("started_at") or "")
    writes = writes_between(kb, before_at, after_at) if before_at and after_at else []
    if not delta and not writes:
        return None

    bench = result.get("benchmark") or {}
    at = _now()
    path = log_dir_for(out_dir) / f"{kb}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "event_id": _next_id(path, at[:10].replace("-", "")),
        "at": at,
        "kb": kb,
        "benchmark": {"name": bench.get("name"), "version": bench.get("version"),
                      "corpus_sha256": bench.get("corpus_sha256"),
                      "qrels_sha256": bench.get("qrels_sha256"),
                      "query_count": bench.get("query_count")},
        "system": {"adapter": system.get("adapter"), "label": system.get("label"),
                   "retriever": system.get("retriever"), "k": system.get("k")},
        "run": {"started_at": after_at, "status": run.get("status"),
                "n_queries": run.get("n_queries"), "n_failed": run.get("n_failed")},
        "before": {"run_at": before_at, "file": before_path.name,
                   "metrics": before_metrics},
        "after": {"metrics": after_metrics},
        "delta": delta,
        "changed": bool(delta),
        "writes": writes,
        "n_writes": len(writes),
        "n_persistent_writes": sum(1 for w in writes if not w.get("ephemeral")),
    }
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return None
    return record


def read_log(kb: str, *, out_dir: str | Path = "eval/benchmarks",
             since: str = "", limit: int = 20) -> list[dict]:
    """读指标变化日志（新 → 旧）。文件不存在返回 []。"""
    path = log_dir_for(out_dir) / f"{kb}.jsonl"
    if not path.is_file():
        return []
    lo = _parse(since) if since else None
    rows: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            at = _parse(row.get("at"))
            if lo is not None and (at is None or at <= lo):
                continue
            rows.append(row)
    except OSError:
        return []
    rows.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
    return rows[:max(1, limit)]


def iter_events(kb: str, out_dir: str | Path = "eval/benchmarks") -> Iterable[dict]:
    yield from read_log(kb, out_dir=out_dir, limit=10**9)
