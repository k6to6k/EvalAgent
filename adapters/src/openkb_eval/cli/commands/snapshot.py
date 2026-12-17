"""`snapshot`：指标快照导出、列表与趋势（EvalAgent 的 metrics.read_snapshot）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...agent import paths
from ...report import snapshot


def add_parser(sub) -> None:
    p = sub.add_parser("snapshot", help="指标快照：export / list / trend")
    ssub = p.add_subparsers(dest="action", required=True)

    exp = ssub.add_parser("export", help="把 RUN/基线报告转成 SNAP-… 快照")
    exp.add_argument("--runs-dir", default="eval/runs",
                     help="RUN 或基线报告目录（默认 eval/runs）")
    exp.add_argument("--source", default="runs", choices=["runs", "bench", "all"],
                     help="runs=指标引擎 RUN；bench=公共基线报告；all=两者")
    exp.add_argument("--kb", default="", help="只导出该知识库")
    exp.add_argument("--home", default="", help="接口层根目录（默认 eval/ 或 OPENKB_AGENT_DIR）")
    exp.add_argument("--window", default="run", help="快照窗口标签（run/day/week/month）")
    exp.add_argument("--force", action="store_true", help="允许重复追加同一 (run_id, metric_id)")
    exp.set_defaults(func=run)

    lst = ssub.add_parser("list", help="列出快照（新 → 旧）")
    lst.add_argument("--kb", required=True)
    lst.add_argument("--metric", default="", help="指标编号，如 M1-02 / B:recall@5")
    lst.add_argument("--since", default="", help="ISO 8601 起始时间（含边界）")
    lst.add_argument("--limit", type=int, default=200)
    lst.add_argument("--home", default="")
    lst.set_defaults(func=run)

    tr = ssub.add_parser("trend", help="单指标趋势：最新值、Δ、连续变差次数、灯序列")
    tr.add_argument("--kb", required=True)
    tr.add_argument("--metric", required=True)
    tr.add_argument("--home", default="")
    tr.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    home = args.home or None
    if args.action == "export":
        try:
            result = snapshot.export(args.runs_dir, home=home, source=args.source,
                                     kb=args.kb, force=args.force, window=args.window)
        except (OSError, ValueError) as exc:
            print(f"快照导出失败：{exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.action == "list":
        rows = snapshot.read(args.kb, home=home, metric_id=args.metric,
                             since=args.since, limit=max(1, args.limit))
        if not rows:
            path = paths.snapshots_dir(home) / f"{args.kb}.jsonl"
            print(f"{args.kb}: 没有快照（{path} 不存在或为空）", file=sys.stderr)
            print("提示：先 `openkb-eval snapshot export --runs-dir eval/runs`。",
                  file=sys.stderr)
            return 2
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0

    if args.action == "trend":
        result = snapshot.trend(args.kb, args.metric, home=home)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("available") else 2

    raise SystemExit(f"未知 snapshot action {args.action!r}")
