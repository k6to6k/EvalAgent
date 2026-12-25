"""`agent`：给智能体组的数据/接口自检——契约、Schema、证据包与现状。"""
from __future__ import annotations

import argparse
import json
import sys

from ...agent import contract, schema_names
from ...agent import status as agent_status
from ...agent.schemas import schema as get_schema
from ...report import r5_rootcause


def _metrics(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def add_parser(sub) -> None:
    p = sub.add_parser("agent", help="智能体数据接口：manifest / schema / evidence / status")
    asub = p.add_subparsers(dest="action", required=True)

    man = asub.add_parser("manifest", help="契约版本、工具白名单、指标目录、路径")
    man.add_argument("--home", default="")
    man.set_defaults(func=run)

    sch = asub.add_parser("schema", help="打印 JSON Schema（省略 name 则全部）")
    sch.add_argument("name", nargs="?", default="")
    sch.set_defaults(func=run)

    ev = asub.add_parser("evidence", help="收集 R5 归因证据包（不落盘、不归因）")
    ev.add_argument("--kb", required=True)
    ev.add_argument("--since", default="")
    ev.add_argument("--until", default="")
    ev.add_argument("--metric", default="")
    ev.add_argument("--home", default="")
    ev.set_defaults(func=run)

    st = asub.add_parser("status", help="接口层现状：快照/提案/案例/周报")
    st.add_argument("--kb", default="")
    st.add_argument("--home", default="")
    st.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    home = args.home or None
    if args.action == "manifest":
        print(json.dumps(contract.manifest(home), ensure_ascii=False, indent=2))
        return 0
    if args.action == "schema":
        if args.name:
            try:
                print(json.dumps(get_schema(args.name), ensure_ascii=False, indent=2))
            except KeyError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            return 0
        print(json.dumps({name: get_schema(name) for name in schema_names()},
                         ensure_ascii=False, indent=2))
        return 0
    if args.action == "evidence":
        report = r5_rootcause.build(
            args.kb, home=home, since=args.since, until=args.until,
            metric_ids=_metrics(args.metric))
        print(json.dumps({
            "kb": report["kb"],
            "window": report["window"],
            "changed": report["changed"],
            "counts": report["counts"],
            "evidence": report["evidence"],
            "notes": report["notes"],
        }, ensure_ascii=False, indent=2))
        return 0
    if args.action == "status":
        print(json.dumps(agent_status.status(args.kb, home=home),
                         ensure_ascii=False, indent=2))
        return 0
    raise SystemExit(f"未知 agent action {args.action!r}")
