"""`audit`：读被测系统的只读审计块（默认 changelog），给 EvalAgent / 评测侧用。

    openkb-eval audit changelog --base-url http://127.0.0.1:8100 \
        --since 2026-10-01T00:00:00+08:00 --page 1 --page-size 100

输出：每条事件一行 JSON（stdout），分页信息写 stderr；`N/A` 时写原因并以退出码 2 结束，
不要把它当成"没有变更"。
"""
from __future__ import annotations

import argparse
import json
import sys

from ...core.errors import ProbeError
from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("audit", help="读取 audit 只读块（changelog / corpus_stats / ...）")
    p.add_argument("scope", nargs="?", default="changelog",
                   help="audit scope，默认 changelog")
    p.add_argument("--since", default="", help="ISO 8601 起始时间（含边界）")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("--page-size", dest="page_size", type=int, default=100)
    add_adapter_args(p)
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    adapter = build_adapter(args)
    try:
        report = adapter.audit([args.scope], since=args.since or None,
                               page=max(1, args.page), page_size=max(1, args.page_size))
    except ProbeError as exc:
        print(f"{args.scope}: 调用失败 {exc.code} {exc.symbol if hasattr(exc, 'symbol') else ''}"
              f" —— {exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:  # 连接失败等：不抛栈，给一行可读原因
        print(f"{args.scope}: 调用失败 —— {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        adapter.close()

    block = report.blocks.get(args.scope)
    if block is None:
        reason = report.degraded.get(args.scope) or "目标未声明或未授权该 scope"
        print(f"{args.scope}: N/A —— {reason}", file=sys.stderr)
        print("注意：不支持不等于没有变更，归因应标“证据不足”。", file=sys.stderr)
        return 2

    if args.scope == "changelog":
        events = block if isinstance(block, list) else []
        for event in events:
            print(json.dumps(event, ensure_ascii=False))
        print(f"page={report.page} page_size={report.page_size} total={report.total}",
              file=sys.stderr)
        return 0

    print(json.dumps(block, ensure_ascii=False, indent=2))
    return 0
