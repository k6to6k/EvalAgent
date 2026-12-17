"""`evolve`：进化提案队列、审批/回滚/证伪与归因案例库（EvalAgent 的 proposal / case）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...evolve import cases, proposals


def _payload(path: str) -> dict:
    if path == "-":
        text = sys.stdin.read()
        source = "stdin"
    else:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"读不了 JSON 文件 {path}：{exc}") from exc
        source = path
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{source} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{source} 必须是 JSON 对象")
    return data


def _dump(item: dict) -> None:
    print(json.dumps(item, ensure_ascii=False, indent=2))


def add_parser(sub) -> None:
    p = sub.add_parser("evolve", help="进化提案与归因案例（人工审批）")
    esub = p.add_subparsers(dest="action", required=True)

    prop = esub.add_parser("propose", help="校验并写入一条 pending 提案")
    prop.add_argument("--file", required=True, help="JSON 文件，- 表示 stdin")
    prop.add_argument("--kb", default="", help="提案缺 kb 时补上")
    prop.add_argument("--home", default="")
    prop.set_defaults(func=run)

    lst = esub.add_parser("list", help="列出提案（新 → 旧）")
    lst.add_argument("--status", default="", choices=[""] + list(proposals.schemas.PROPOSAL_STATUSES))
    lst.add_argument("--kb", default="")
    lst.add_argument("--limit", type=int, default=100)
    lst.add_argument("--home", default="")
    lst.set_defaults(func=run)

    show = esub.add_parser("show", help="查看一条提案全文")
    show.add_argument("id")
    show.add_argument("--home", default="")
    show.set_defaults(func=run)

    approve = esub.add_parser("approve", help="人工批准（登记 applied_change）")
    approve.add_argument("id")
    approve.add_argument("--by", required=True, help="审批人（必填，留痕）")
    approve.add_argument("--note", default="")
    approve.add_argument("--force", action="store_true",
                         help="证据不足的提案也可批准（会留痕）")
    approve.add_argument("--home", default="")
    approve.set_defaults(func=run)

    reject = esub.add_parser("reject", help="人工拒绝（归档，不生效）")
    reject.add_argument("id")
    reject.add_argument("--by", required=True)
    reject.add_argument("--note", default="")
    reject.add_argument("--home", default="")
    reject.set_defaults(func=run)

    rollback = esub.add_parser("rollback", help="人工回滚（登记回滚记录）")
    rollback.add_argument("id")
    rollback.add_argument("--by", required=True)
    rollback.add_argument("--note", default="")
    rollback.add_argument("--home", default="")
    rollback.set_defaults(func=run)

    verify = esub.add_parser("verify", help="核对一条生效提案的收益")
    verify.add_argument("id")
    verify.add_argument("--home", default="")
    verify.set_defaults(func=run)

    due = esub.add_parser("check-due", help="批量核对：达标置 verified，过期未达标置 falsified")
    due.add_argument("--home", default="")
    due.set_defaults(func=run)

    dec = esub.add_parser("decisions", help="决策留痕（新 → 旧）")
    dec.add_argument("--limit", type=int, default=50)
    dec.add_argument("--home", default="")
    dec.set_defaults(func=run)

    st = esub.add_parser("stats", help="提案统计")
    st.add_argument("--home", default="")
    st.set_defaults(func=run)

    case = esub.add_parser("case", help="归因案例库：add / list / search / stats")
    csub = case.add_subparsers(dest="case_action", required=True)
    add = csub.add_parser("add", help="追加一条归因案例")
    add.add_argument("--file", required=True)
    add.add_argument("--kb", default="")
    add.add_argument("--home", default="")
    add.set_defaults(func=run)
    clist = csub.add_parser("list", help="列出案例")
    clist.add_argument("--kb", default="")
    clist.add_argument("--limit", type=int, default=100)
    clist.add_argument("--home", default="")
    clist.set_defaults(func=run)
    csearch = csub.add_parser("search", help="按关键字/类别/指标检索历史案例")
    csearch.add_argument("--kb", default="")
    csearch.add_argument("--query", default="")
    csearch.add_argument("--category", default="", choices=[""] + list(proposals.schemas.ROOT_CAUSES))
    csearch.add_argument("--metric", default="")
    csearch.add_argument("--rule", default="")
    csearch.add_argument("--limit", type=int, default=20)
    csearch.add_argument("--home", default="")
    csearch.set_defaults(func=run)
    cstats = csub.add_parser("stats", help="案例库统计")
    cstats.add_argument("--home", default="")
    cstats.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    home = args.home or None
    try:
        if args.action == "propose":
            proposal = proposals.draft(_payload(args.file), home=home, kb=args.kb)
            _dump(proposal)
            if "evidence_insufficient" in (proposal.get("flags") or []):
                print("提示：证据里没有 CHG- 变更记录，已强制低置信度；批准需 --force。",
                      file=sys.stderr)
            return 0
        if args.action == "list":
            for item in proposals.list_proposals(home=home, status=args.status,
                                                 kb=args.kb, limit=args.limit):
                print(json.dumps(item, ensure_ascii=False))
            return 0
        if args.action == "show":
            _dump(proposals.get(args.id, home=home))
            return 0
        if args.action == "approve":
            item = proposals.approve(args.id, by=args.by, note=args.note,
                                     force=args.force, home=home)
            _dump({"proposal_id": item["proposal_id"], "status": item["status"],
                   "approved_by": item["approved_by"],
                   "applied_change_id": item["applied_change_id"]})
            return 0
        if args.action == "reject":
            item = proposals.reject(args.id, by=args.by, note=args.note, home=home)
            _dump({"proposal_id": item["proposal_id"], "status": item["status"]})
            return 0
        if args.action == "rollback":
            item = proposals.rollback(args.id, by=args.by, note=args.note, home=home)
            _dump({"proposal_id": item["proposal_id"], "status": item["status"]})
            return 0
        if args.action == "verify":
            _dump(proposals.verify(args.id, home=home))
            return 0
        if args.action == "check-due":
            _dump(proposals.check_due(home=home))
            return 0
        if args.action == "decisions":
            for row in proposals.decisions(home=home, limit=args.limit):
                print(json.dumps(row, ensure_ascii=False))
            return 0
        if args.action == "stats":
            _dump(proposals.stats(home=home))
            return 0
        if args.action == "case":
            if args.case_action == "add":
                _dump(cases.add(_payload(args.file), home=home, kb=args.kb))
                return 0
            if args.case_action == "list":
                for row in cases.list_cases(home=home, kb=args.kb, limit=args.limit):
                    print(json.dumps(row, ensure_ascii=False))
                return 0
            if args.case_action == "search":
                rows = cases.search(home=home, kb=args.kb, query=args.query,
                                    category=args.category, metric=args.metric,
                                    rule=args.rule, limit=args.limit)
                if not rows:
                    print("没有命中历史案例；这本身就是一条信息（新问题，不是复发）。",
                          file=sys.stderr)
                    return 2
                for row in rows:
                    print(json.dumps(row, ensure_ascii=False))
                return 0
            if args.case_action == "stats":
                _dump(cases.stats(home=home))
                return 0
    except (proposals.ProposalError, ValueError, KeyError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        problems = getattr(exc, "problems", None) or []
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    raise SystemExit(f"未知 evolve action {args.action!r}")
