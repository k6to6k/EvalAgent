"""`adapter`：本地适配器注册表的 list / register。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ...adapters.sdk import builtin_names, load_registry, register_from_file


def add_parser(sub) -> None:
    p = sub.add_parser("adapter", help="本地适配器注册表")
    p.add_argument("action", choices=["list", "register"])
    p.add_argument("--config", default="")
    p.add_argument("--registry", default="")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.action == "list":
        registry = load_registry(Path(args.registry) if args.registry else None)
        print(json.dumps({"builtin": builtin_names(), "registered": sorted(registry)},
                         ensure_ascii=False, indent=2))
        return 0
    if args.action == "register":
        if not args.config:
            raise SystemExit("register 需要 --config <adapter.yaml>")
        entry = register_from_file(args.config, registry_path=Path(args.registry)
                                   if args.registry else None)
        print(json.dumps({k: v for k, v in entry.items() if k != "config"},
                         ensure_ascii=False, indent=2))
        return 0
    raise SystemExit(f"未知 action {args.action!r}")
