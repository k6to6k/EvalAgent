"""智能体接口层的路径、编号与 JSONL 读写小工具。

目录约定（`home` 默认仓库根下的 `eval/`，可用 `OPENKB_AGENT_DIR` 覆盖）：

    <home>/snapshots/<kb>.jsonl       SNAP-YYYYMMDD-NNNN   指标快照（只读追加）
    <home>/proposals/inbox/PROP-*.json                     进化提案
    <home>/proposals/decisions.jsonl                       状态流转（只追加）
    <home>/proposals/applied.jsonl                         applied_change / 回滚记录
    <home>/cases/<kb>.jsonl           CASE-YYYYMMDD-NNNN   归因案例（只追加）
    <home>/reports/                   R2-… / R5-… 报告
    <home>/changelog/<kb>.jsonl       被测系统变更日志（与探针共用，可用环境变量覆盖）

编号规则与 `report/metric_log.py` 一致：按天递增、跨进程从文件里推导，不依赖数据库。
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_HOME = Path("eval")
_SAFE_ID = re.compile(r"^(SNAP|EVT|PROP|APL|CASE|R2|R5)-\d{8}-\d{4}$")


# ---------------------------------------------------------------- 目录
def home_dir(home: str | Path | None = None) -> Path:
    """接口层根目录：显式参数 > `OPENKB_AGENT_DIR` > `eval/`。"""
    if home:
        return Path(home)
    env = os.environ.get("OPENKB_AGENT_DIR")
    return Path(env) if env else DEFAULT_HOME


def snapshots_dir(home: str | Path | None = None) -> Path:
    return home_dir(home) / "snapshots"


def proposals_dir(home: str | Path | None = None) -> Path:
    return home_dir(home) / "proposals"


def inbox_dir(home: str | Path | None = None) -> Path:
    return proposals_dir(home) / "inbox"


def cases_dir(home: str | Path | None = None) -> Path:
    return home_dir(home) / "cases"


def reports_dir(home: str | Path | None = None) -> Path:
    return home_dir(home) / "reports"


def changelog_dir(home: str | Path | None = None) -> Path:
    """被测系统 changelog 目录；探针侧已支持同名环境变量。"""
    env = os.environ.get("OPENKB_CHANGELOG_DIR")
    return Path(env) if env else home_dir(home) / "changelog"


def decisions_path(home: str | Path | None = None) -> Path:
    return proposals_dir(home) / "decisions.jsonl"


def applied_path(home: str | Path | None = None) -> Path:
    return proposals_dir(home) / "applied.jsonl"


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- 时间 / 编号
def now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def parse_ts(value: Any) -> datetime | None:
    """ISO 8601 → 带时区 datetime；解析不了返回 None（不猜）。"""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _day(now: str | None = None) -> str:
    return (now or now_iso())[:10].replace("-", "")


def next_log_id(prefix: str, path: str | Path, *, now: str | None = None) -> str:
    """`PREFIX-YYYYMMDD-NNNN`：数文件里同前缀的行数（只追加日志用）。"""
    day = _day(now)
    stem = f"{prefix}-{day}-"
    count = 0
    p = Path(path)
    if p.is_file():
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                if stem in line:
                    count += 1
        except OSError:
            count = 0
    return f"{stem}{count + 1:04d}"


def next_file_id(prefix: str, directory: str | Path, *, now: str | None = None) -> str:
    """`PREFIX-YYYYMMDD-NNNN`：数目录里同前缀的文件（提案这类一文件一条）。"""
    day = _day(now)
    stem = f"{prefix}-{day}-"
    count = 0
    root = Path(directory)
    if root.is_dir():
        count = sum(1 for p in root.glob(f"{stem}*.json") if p.is_file())
    return f"{stem}{count + 1:04d}"


def safe_id(value: str) -> str:
    """只接受已知前缀的编号，防止把路径拼进文件名。"""
    text = str(value or "").strip()
    if not _SAFE_ID.match(text):
        raise ValueError(f"非法编号：{value!r}")
    return text


# ---------------------------------------------------------------- JSONL
def read_jsonl(path: str | Path) -> list[dict]:
    """读 JSONL；坏行跳过，不打断整条时间线。"""
    p = Path(path)
    if not p.is_file():
        return []
    rows: list[dict] = []
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def append_jsonl(path: str | Path, row: dict) -> Path:
    """追加一行；目录不存在就建。写失败会抛 OSError，由调用方决定是否降级。"""
    p = Path(path)
    ensure_dir(p.parent)
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return p


def write_json_atomic(path: str | Path, payload: Any, *, indent: int = 2) -> Path:
    """先写临时文件再替换：读者永远看不到半份 JSON。"""
    p = Path(path)
    ensure_dir(p.parent)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, p)
    return p


def iter_files(directory: str | Path, pattern: str) -> Iterable[Path]:
    root = Path(directory)
    if not root.is_dir():
        return ()
    return sorted((p for p in root.glob(pattern) if p.is_file()), key=lambda p: p.name)
