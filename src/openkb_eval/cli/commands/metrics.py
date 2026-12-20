"""`metrics`：读评测端的指标变化日志（`eval/metrics/<kb>.jsonl`）。

    openkb-eval metrics --kb wiki_zh --since 2026-11-18 --limit 20

记录由 `bench run` 在写报告后生成：与上一次同 (kb, adapter, benchmark 版本) 的 RUN 对比，
给出指标差值与窗口内被测系统的变更事件。没有日志时写原因并以退出码 2 结束——
**"没有记录"不等于"指标没变"**。
"""
from __future__ import annotations

import argparse
import json
import sys

from ...report.metric_log import log_dir_for, read_log


def add_parser(sub) -> None:
    p = sub.add_parser("metrics", help="读指标变化日志（知识库写入后的指标变化）")
    p.add_argument("--kb", required=True, help="知识库名，如 wiki_zh")
    p.add_argument("--since", default="", help="ISO 8601 起始时间（不含），空=全部")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--out", default="eval/benchmarks",
                   help="RUN 归档目录；指标日志默认在同级 metrics/")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    rows = read_log(args.kb, out_dir=args.out, since=args.since, limit=max(1, args.limit))
    if not rows:
        path = log_dir_for(args.out) / f"{args.kb}.jsonl"
        print(f"{args.kb}: 没有指标变化记录（{path} 不存在或为空）", file=sys.stderr)
        print("提示：记录在 `openkb-eval bench run` 写报告时生成；首轮没有基线所以不写。",
              file=sys.stderr)
        return 2
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0
