"""`query`：单题问答，打印统一 QueryResult。"""
from __future__ import annotations

import argparse
import json

from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("query", help="单题问答")
    add_adapter_args(p)
    p.add_argument("--question", required=True)
    p.add_argument("--timeout-ms", dest="timeout_ms", type=int, default=30000)
    p.add_argument("--trace", action="store_true")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    adapter = build_adapter(args)
    try:
        result = adapter.query(args.question, timeout_ms=args.timeout_ms, trace=args.trace)
    finally:
        adapter.close()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0
