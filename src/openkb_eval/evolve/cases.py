"""归因知识库：把每一次归因（LLM 或规则模板）落成可检索的历史案例。

设计 §4.4：同类劣化第二次出现时必须能命中历史案例。这里只做**追加写**：

    <home>/cases/<kb>.jsonl    一行一条 CASE-YYYYMMDD-NNNN

案例不可修改（审计档案）。审批结果、收益证伪写在提案的 `verified_effect` /
`decisions.jsonl` 里；如需把结果回填到知识库，用新的案例记录表达（保留原案）。

检索是离线关键词 + 精确字段过滤：`rule` / `metric` / `category` 是硬过滤，
`query` 只影响排序。没有历史案例时返回空列表并说明，不编。
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from ..agent import paths, schemas

SCHEMA_VERSION = "1.0"
_ID_PREFIX = "CASE"
_TOKEN = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def _all_files(home: str | Path | None) -> list[Path]:
    root = paths.cases_dir(home)
    return sorted(root.glob("*.jsonl")) if root.is_dir() else []


def _cases(home: str | Path | None, kb: str = "") -> list[dict]:
    files = (_all_files(home) if not kb
             else [paths.cases_dir(home) / f"{kb}.jsonl"])
    rows: list[dict] = []
    for path in files:
        rows.extend(paths.read_jsonl(path))
    return rows


def _next_id(home: str | Path | None, now: str) -> str:
    day = now[:10].replace("-", "")
    prefix = f"{_ID_PREFIX}-{day}-"
    top = 0
    for path in _all_files(home):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if prefix in line:
                    top += 1
        except OSError:
            continue
    return f"{prefix}{top + 1:04d}"


def add(payload: dict, *, home: str | Path | None = None, kb: str = "",
        now: str | None = None) -> dict:
    """校验并追加一条归因案例。"""
    if not isinstance(payload, dict):
        raise ValueError("案例必须是 JSON 对象")
    problems = schemas.validate(payload, schemas.CASE_INPUT_SCHEMA)
    if problems:
        raise ValueError("案例不合法：" + "；".join(problems))
    case = copy.deepcopy(payload)
    case.setdefault("schema_version", SCHEMA_VERSION)
    case["kb"] = str(case.get("kb") or kb or "").strip()
    if not case["kb"]:
        raise ValueError("案例缺 kb（可用 --kb 指定）")
    case.setdefault("outcome", "pending")
    stamp = now or paths.now_iso()
    case["case_id"] = _next_id(home, stamp)
    case["created_at"] = stamp
    check = schemas.validate(case, schemas.CASE_SCHEMA)
    if check:
        raise ValueError("生成的案例不合法：" + "；".join(check))
    paths.append_jsonl(paths.cases_dir(home) / f"{case['kb']}.jsonl", case)
    return case


def list_cases(*, home: str | Path | None = None, kb: str = "", limit: int = 100) -> list[dict]:
    rows = _cases(home, kb)
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return rows[:max(1, int(limit))] if limit else rows


def get(case_id: str, *, home: str | Path | None = None) -> dict:
    for row in _cases(home):
        if row.get("case_id") == case_id:
            return row
    raise KeyError(f"案例不存在：{case_id}")


def _tokens(query: str) -> list[str]:
    return [t.lower() for t in _TOKEN.split(str(query or "")) if len(t) >= 2]


def search(*, home: str | Path | None = None, kb: str = "", query: str = "",
           category: str = "", metric: str = "", rule: str = "",
           limit: int = 20) -> list[dict]:
    """硬过滤 rule/metric/category，按关键词命中数排序。"""
    tokens = _tokens(query)
    found: list[dict] = []
    for case in _cases(home, kb):
        cause = case.get("root_cause") or {}
        trigger = case.get("trigger") or {}
        if category and cause.get("category") != category:
            continue
        if metric and metric not in (trigger.get("metrics") or []):
            continue
        if rule and trigger.get("rule") != rule:
            continue
        text = json.dumps(case, ensure_ascii=False).lower()
        score = sum(1 for token in tokens if token in text)
        if tokens and score == 0 and not (category or metric or rule):
            continue
        found.append({**case, "score": score})
    found.sort(key=lambda row: (row.get("score", 0), str(row.get("created_at") or "")),
               reverse=True)
    return found[:max(1, int(limit))] if limit else found


def match(trigger: dict, root_cause: dict, *, home: str | Path | None = None,
          kb: str = "", limit: int = 5) -> list[dict]:
    """按 trigger/root_cause 找同类历史案例；没有就返回空列表。"""
    metrics = (trigger or {}).get("metrics") or []
    return search(
        home=home, kb=kb,
        query=str((root_cause or {}).get("detail") or "") + " " + " ".join(metrics),
        category=str((root_cause or {}).get("category") or ""),
        metric=str(metrics[0]) if metrics else "",
        rule=str((trigger or {}).get("rule") or ""),
        limit=limit,
    )


def stats(*, home: str | Path | None = None) -> dict:
    rows = _cases(home)
    by_kb: dict[str, int] = {}
    by_category: dict[str, int] = {}
    for row in rows:
        by_kb[row.get("kb")] = by_kb.get(row.get("kb"), 0) + 1
        category = (row.get("root_cause") or {}).get("category") or "unknown"
        by_category[category] = by_category.get(category, 0) + 1
    return {"total": len(rows), "by_kb": by_kb, "by_category": by_category,
            "dir": str(paths.cases_dir(home)).replace("\\", "/")}
