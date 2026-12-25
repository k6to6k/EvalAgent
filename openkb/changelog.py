"""变更日志：落盘、跨重启、可 `since`/分页查询的只读事件流。

EvalAgent 的"感知/归因"只读这个文件，不读进程内存：

    eval/changelog/<kb>.jsonl     一行一个事件（默认目录，可用 OPENKB_CHANGELOG_DIR 覆盖）

事件 schema v1（与《探针适配器组_对接EvalAgent.md》§4.1 一致）：

    {"event_id": "CHG-20261107-0001", "at": "2026-11-07T06:00:00+00:00",
     "op": "build|dataset_switch|embedding_change|config_snapshot|
            inject|inject_rejected|rollback|rollback_residual|export",
     "kb": "wiki_zh", "actor": "build_kb|serve|probe|test", "scope": "corpus|retrieval|extraction|config|security",
     "schema_version": "1.0", "probe_version": "1.0.0",
     "before": {...}, "after": {...}, "detail": "...", "doc_id": "..."}

纪律：
- **不写密钥、不写原文**：所有字段过 `_redact`（token/secret 类键置 `***`，字符串截断）。
- 写入是"尽最大努力"：磁盘不可写只记 warning，绝不让探针主流程失败。
- `at` 一律 ISO 8601 带时区；文件按写入顺序追加，读取时倒序（新→旧）。
- `event_id` 单调、可去重：`CHG-<YYYYMMDD>-<序号>`，按 (kb, 日) 递增。
- 保留期默认 365 天，启动时 `prune` 一次；单次响应仍受 `page_size` 上限保护。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
RETENTION_DAYS = 365
EVENT_CLASSES: tuple[str, ...] = (
    "build", "dataset_switch", "embedding_change", "config_snapshot",
    "inject", "inject_rejected", "rollback", "rollback_residual", "export",
)
# 这些键名一旦出现就把值抹掉：宁可少一条信息，也不让密钥进日志。
_SECRET_KEYS: tuple[str, ...] = (
    "token", "auth", "authorization", "api_key", "apikey", "secret",
    "password", "cleanup_token", "cookie",
)
_MAX_STR = 240
_lock = threading.RLock()
_day_counters: dict[tuple[str, str], int] = {}

_log = logging.getLogger("openkb.changelog")


# ------------------------------------------------------------------ 路径 / 时间
def root_dir() -> Path:
    env = os.environ.get("OPENKB_CHANGELOG_DIR", "").strip()
    if env:
        return Path(env)
    from . import config

    return config.ROOT / "eval" / "changelog"


def path_for(kb: str) -> Path:
    return root_dir() / f"{kb or 'default'}.jsonl"


def parse_ts(value: Any) -> datetime | None:
    """ISO 8601 → 带时区 datetime；解析不了返回 None（调用方决定丢弃还是报错）。"""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ 脱敏
def _redact(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if any(secret in str(key).lower() for secret in _SECRET_KEYS):
                out[str(key)] = "***"
            else:
                out[str(key)] = _redact(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(item, depth + 1) for item in list(value)[:50]]
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "…"
    return value


# ------------------------------------------------------------------ 读
def _iter_events(path: Path):
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # 半行/坏行：跳过，不打断整条时间线
                if isinstance(event, dict):
                    yield event
    except OSError as exc:
        _log.warning("changelog 读取失败（%s）：%s", path, exc)


def read(kb: str, *, since: Any = None, page: int = 1, page_size: int = 200,
         ops: tuple[str, ...] | None = None) -> tuple[list[dict], int]:
    """返回 (本页事件, 总数)。事件按时间倒序；`since` 含边界（>=）。"""
    cutoff = parse_ts(since) if since not in (None, "") else None
    events: list[dict] = []
    for event in _iter_events(path_for(kb)):
        if ops and event.get("op") not in ops:
            continue
        if cutoff is not None:
            at = parse_ts(event.get("at"))
            if at is None or at < cutoff:
                continue
        events.append(event)
    events.reverse()  # 文件是追加顺序，倒过来就是新→旧
    total = len(events)
    start = (max(1, int(page)) - 1) * max(1, int(page_size))
    return events[start:start + max(1, int(page_size))], total


def read_all(kb: str, *, since: Any = None, ops: tuple[str, ...] | None = None) -> list[dict]:
    """读过滤后的全部事件（倒序），供 audit scope 用；分页由调用方做。"""
    cutoff = parse_ts(since) if since not in (None, "") else None
    events: list[dict] = []
    for event in _iter_events(path_for(kb)):
        if ops and event.get("op") not in ops:
            continue
        if cutoff is not None:
            at = parse_ts(event.get("at"))
            if at is None or at < cutoff:
                continue
        events.append(event)
    events.reverse()
    return events


def last_event(kb: str, op: str | None = None) -> dict | None:
    found = None
    for event in _iter_events(path_for(kb)):
        if op is None or event.get("op") == op:
            found = event
    return found


def count(kb: str, op: str | None = None) -> int:
    return sum(1 for event in _iter_events(path_for(kb)) if op is None or event.get("op") == op)


# ------------------------------------------------------------------ 写
def _last_line(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8", "ignore").strip().splitlines()
        return json.loads(tail[-1]) if tail else None
    except (OSError, ValueError):
        return None


def _next_id(kb: str, day: str, path: Path) -> str:
    key = (kb, day)
    with _lock:
        if key not in _day_counters:
            last = _last_line(path)
            seq = 0
            if last:
                event_id = str(last.get("event_id") or "")
                if event_id.startswith(f"CHG-{day}-"):
                    try:
                        seq = int(event_id.rsplit("-", 1)[1])
                    except ValueError:
                        seq = 0
            _day_counters[key] = seq
        _day_counters[key] += 1
        return f"CHG-{day}-{_day_counters[key]:04d}"


def append(kb: str, op: str, *, actor: str = "probe", scope: str = "security",
           detail: str = "", before: dict | None = None, after: dict | None = None,
           **fields: Any) -> dict | None:
    """追加一条事件。失败返回 None，绝不抛给调用方。"""
    if op not in EVENT_CLASSES:
        raise ValueError(f"未知事件类型 {op!r}，允许：{EVENT_CLASSES}")
    at = now_iso()
    path = path_for(kb)
    try:
        from .probe import PROBE_VERSION  # 延迟导入，避免与 probe 循环依赖

        version = PROBE_VERSION
    except Exception:  # pragma: no cover - 单测直接 import 本模块时
        version = ""
    event: dict[str, Any] = {
        "event_id": _next_id(kb, at[:10].replace("-", ""), path),
        "at": at,
        "op": op,
        "kb": kb,
        "actor": actor,
        "scope": scope,
        "schema_version": SCHEMA_VERSION,
        "probe_version": version,
        "detail": _redact(detail),
    }
    if before is not None:
        event["before"] = _redact(before)
    if after is not None:
        event["after"] = _redact(after)
    for key, value in fields.items():
        if value is None:
            continue
        secret_key = any(secret in str(key).lower() for secret in _SECRET_KEYS)
        event[str(key)] = "***" if secret_key else _redact(value)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _lock, path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError as exc:
        _log.warning("changelog 写入失败（%s）：%s", path, exc)
        return None
    return event


# ------------------------------------------------------------------ 生命周期
def ensure_export(kb: str, by: str = "serve.py") -> dict | None:
    """每个库至少有一条 export 事件（增量同步的起点）；已有就不重复写。"""
    if count(kb, "export"):
        return None
    return append(kb, "export", actor="serve", scope="config", detail=by)


def record_startup(kb: str, *, config_summary: dict, embedding: dict,
                   dataset: dict | None = None) -> list[dict]:
    """服务启动时调用：只在"变了"的时候写 config/embedding/dataset 事件。

    返回本次实际写入的事件（便于测试与运维核验），不写时返回空列表。
    """
    written: list[dict] = []
    if not kb:
        return written
    export = ensure_export(kb)
    if export:
        written.append(export)

    last_config = last_event(kb, "config_snapshot")
    previous = (last_config or {}).get("after") or {}
    if not last_config:
        event = append(kb, "config_snapshot", actor="serve", scope="config",
                       detail="服务启动，首次记录配置摘要", after=config_summary)
        written.append(event) if event else None
    elif previous.get("config_hash") != config_summary.get("config_hash"):
        event = append(kb, "config_snapshot", actor="serve", scope="config",
                       detail="配置变更", before=previous, after=config_summary)
        written.append(event) if event else None

    last_embedding = last_event(kb, "embedding_change")
    previous = (last_embedding or {}).get("after") or {}
    if not last_embedding:
        event = append(kb, "embedding_change", actor="serve", scope="retrieval",
                       detail="首次记录索引指纹", after=embedding)
        written.append(event) if event else None
    elif previous.get("version_fingerprint") != embedding.get("version_fingerprint"):
        event = append(kb, "embedding_change", actor="serve", scope="retrieval",
                       detail="索引/嵌入版本变更", before=previous, after=embedding)
        written.append(event) if event else None

    if dataset:
        last_dataset = last_event(kb, "dataset_switch")
        previous = (last_dataset or {}).get("after") or {}
        if not last_dataset:
            event = append(kb, "dataset_switch", actor="serve", scope="corpus",
                           detail="首次登记知识库", after=dataset)
            written.append(event) if event else None
        elif previous.get("corpus_sha256") != dataset.get("corpus_sha256"):
            event = append(kb, "dataset_switch", actor="serve", scope="corpus",
                           detail="语料变更", before=previous, after=dataset)
            written.append(event) if event else None

    prune(kb)
    return [event for event in written if event]


def prune(kb: str, keep_days: int = RETENTION_DAYS) -> int:
    """按保留期裁掉旧事件；返回裁掉条数。"""
    path = path_for(kb)
    if not path.exists():
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(keep_days)))
    kept: list[dict] = []
    removed = 0
    for event in _iter_events(path):
        at = parse_ts(event.get("at"))
        if at is not None and at < cutoff:
            removed += 1
            continue
        kept.append(event)
    if not removed:
        return 0
    try:
        with _lock:
            tmp = path.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as f:
                for event in kept:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
            tmp.replace(path)
    except OSError as exc:  # pragma: no cover - 磁盘异常
        _log.warning("changelog 轮转失败（%s）：%s", path, exc)
        return 0
    return removed


def reset_day_counters() -> None:
    """测试用：清掉进程内 event_id 计数器（不删文件）。"""
    with _lock:
        _day_counters.clear()
