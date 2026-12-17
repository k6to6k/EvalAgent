"""`report`：R2 周报、R5 归因报告与两次 RUN 对比。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...agent import paths
from ...report import r2_regression, r5_rootcause


def _metrics(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def add_parser(sub) -> None:
    p = sub.add_parser("report", help="报告：r2 水位周报 / r5 归因 / compare 对比")
    rsub = p.add_subparsers(dest="action", required=True)

    r2 = rsub.add_parser("r2", help="从快照生成周度水位报告")
    r2.add_argument("--kb", required=True)
    r2.add_argument("--week", required=True, help="ISO 周次，如 2026-W46")
    r2.add_argument("--out", default="", help="报告目录（默认 eval/reports）")
    r2.add_argument("--home", default="")
    r2.set_defaults(func=run)

    r5 = rsub.add_parser("r5", help="生成 R5 归因证据包与报告")
    r5.add_argument("--kb", required=True)
    r5.add_argument("--since", default="")
    r5.add_argument("--until", default="")
    r5.add_argument("--metric", default="", help="逗号分隔指标编号（默认全部）")
    r5.add_argument("--out", default="")
    r5.add_argument("--home", default="")
    r5.add_argument("--no-write", action="store_true", help="只打印，不落盘")
    r5.set_defaults(func=run)

    cmp = rsub.add_parser("compare", help="对比两份 RUN/基线报告")
    cmp.add_argument("--baseline", required=True)
    cmp.add_argument("--current", required=True)
    cmp.add_argument("--threshold", type=float, default=0.02)
    cmp.add_argument("--md", default="", help="把 Markdown 写到该路径")
    cmp.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except NotImplementedError as exc:
        # 报告层整体骨架化（2026-12-07），这里给可读提示而不是堆栈
        print(f"报告层尚未实现：{exc}")
        print("骨架见 src/openkb_eval/report/r*.py；原料（RUN + cases.jsonl）已就绪，待实现。")
        return 2


def _run(args: argparse.Namespace) -> int:
    if args.action == "r2":
        try:
            report = r2_regression.weekly(args.kb, args.week, home=args.home or None)
        except ValueError as exc:
            print(f"周报生成失败：{exc}", file=sys.stderr)
            return 1
        paths_written = r2_regression.write_weekly(report, args.out or paths.reports_dir(
            args.home or None))
        print(json.dumps({
            "report_id": report["report_id"],
            "kb": report["kb"],
            "week": report["week"],
            "counts": report["counts"],
            "degraded": report["degraded"],
            "available": report["available"],
            "notes": report["notes"],
            "paths": paths_written,
        }, ensure_ascii=False, indent=2))
        return 0 if report["available"] else 2

    if args.action == "r5":
        report = r5_rootcause.build(
            args.kb, home=args.home or None, since=args.since, until=args.until,
            metric_ids=_metrics(args.metric))
        paths_written = None
        if not args.no_write:
            root = Path(args.out) if args.out else paths.reports_dir(args.home or None)
            paths_written = r5_rootcause.write(report, root)
        print(json.dumps({
            "report_id": report["report_id"],
            "kb": report["kb"],
            "window": report["window"],
            "counts": report["counts"],
            "changed": report["changed"],
            "notes": report["notes"],
            "paths": paths_written,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.action == "compare":
        try:
            baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
            current = json.loads(Path(args.current).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"读不了 RUN：{exc}", file=sys.stderr)
            return 1
        diff = r2_regression.compare_runs(baseline, current, threshold=args.threshold)
        markdown = r2_regression.render_markdown(diff)
        if args.md:
            Path(args.md).write_text(markdown, encoding="utf-8")
            print(f"已写入 {args.md}", file=sys.stderr)
        print(markdown)
        return 0

    raise SystemExit(f"未知 report action {args.action!r}")
