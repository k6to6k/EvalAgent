"""`retrieve`：单次检索，打印统一 RetrieveResult。"""
from __future__ import annotations

import argparse
import json

from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("retrieve", help="单次检索")
    add_adapter_args(p)
    p.add_argument("--query", required=True)
    p.add_argument("--k", type=int, default=10)
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    adapter = build_adapter(args)
    try:
        result = adapter.retrieve(args.query, k=args.k)
    finally:
        adapter.close()
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0
