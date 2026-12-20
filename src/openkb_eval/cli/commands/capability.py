"""`capability`：打印能力清单与可达指标矩阵。"""
from __future__ import annotations

import argparse
import json
import sys

from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("capability", help="打印能力清单与可达指标矩阵")
    add_adapter_args(p)
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    adapter = build_adapter(args)
    try:
        manifest = adapter.capability(refresh=True)
        payload = manifest.to_dict()
        payload["defects"] = adapter.defects()
    finally:
        adapter.close()
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    reachable, na = manifest.metrics()
    print(f"\n可达指标 {len(reachable)} 项：{', '.join(reachable)}", file=sys.stderr)
    print(f"N/A {len(na)} 项（每条带原因，禁止输出估计值）：", file=sys.stderr)
    for mid, reason in na.items():
        print(f"  - {mid}: {reason}", file=sys.stderr)
    return 0
