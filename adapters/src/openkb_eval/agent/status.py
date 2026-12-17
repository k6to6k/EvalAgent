"""接口层现状：智能体启动时先看这一眼，决定"能不能读、有没有新数据"。

只返回计数与最新时间，不返回正文；缺什么就显式 `exists=false` / `count=0`，
不让调用方把"没数据"误读成"没变化"。
"""
from __future__ import annotations

from pathlib import Path

from . import paths
from .contract import AGENT_CONTRACT_VERSION


def status(kb: str = "", home: str | Path | None = None) -> dict:
    from ..evolve import proposals
    from ..report import snapshot

    rows = snapshot.read(kb, home=home, limit=0) if kb else []
    latest = rows[0] if rows else None
    reports = paths.reports_dir(home)
    r2 = sorted(reports.glob("R2-*.json")) if reports.is_dir() else []
    r5 = sorted(reports.glob("R5-*.json")) if reports.is_dir() else []
    changelog = paths.changelog_dir(home) / f"{kb}.jsonl" if kb else None
    changelog_rows = paths.read_jsonl(changelog) if changelog else []
    return {
        "contract_version": AGENT_CONTRACT_VERSION,
        "kb": kb,
        "home": str(paths.home_dir(home)).replace("\\", "/"),
        "snapshots": {
            "count": len(rows),
            "metrics": sorted({str(row.get("metric_id")) for row in rows}),
            "latest_run_at": (latest or {}).get("run_at"),
            "path": (str(paths.snapshots_dir(home) / f"{kb}.jsonl").replace("\\", "/")
                     if kb else None),
        },
        "proposals": proposals.stats(home=home),
        "cases": _case_counts(home),
        "changelog": {
            "exists": bool(changelog and changelog.is_file()),
            "count": len(changelog_rows),
            "latest_at": max((str(row.get("at") or "") for row in changelog_rows),
                             default=""),
            "path": str(changelog).replace("\\", "/") if changelog else None,
        },
        "reports": {
            "r2": [p.name for p in r2[-3:]],
            "r5": [p.name for p in r5[-3:]],
            "dir": str(reports).replace("\\", "/"),
        },
    }


def _case_counts(home: str | Path | None) -> dict:
    from ..evolve import cases

    return cases.stats(home=home)
