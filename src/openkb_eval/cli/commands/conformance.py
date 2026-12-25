"""`conformance`：跑规范 L1 + 扩展 L2，并归档报告。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ...probes.conformance import load_case_ids, run_conformance, write_report
from ..common import DEFAULT_RESULT_DIR


def add_parser(sub) -> None:
    p = sub.add_parser("conformance", help="跑规范 L1-01..L1-15 一致性套件（+ 扩展 L2）")
    p.add_argument("--targets", default="all",
                   help="all | mock | openkb | blackbox | llama | "
                        "adapter:<adapter.yaml 路径>（对我们交付的配置驱动适配器跑套件）")
    p.add_argument("--cases", default="", help="只跑指定用例，如 L1-01,L1-05")
    p.add_argument("--out", default="", help="结果归档目录（默认 eval/conformance）")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    case_ids = load_case_ids(args.cases)
    report = run_conformance(which=args.targets, case_ids=case_ids, verbose=True)
    out_dir = Path(args.out) if args.out else DEFAULT_RESULT_DIR
    paths = write_report(report, out_dir)
    print("\n结果已归档：")
    for kind, path in paths.items():
        print(f"  {kind:<9s} {path}")
    failures = report["summary"].get("l1", {}).get("FAIL", 0)
    if failures:
        print(f"\n不达标：{failures} 条规范 L1 FAIL（AC-01 任一条 FAIL 即适配器不达标）",
              file=sys.stderr)
        return 1
    l2_fail = report["summary"].get("l2", {}).get("FAIL", 0)
    if l2_fail:
        print(f"\n注意：扩展组 L2 有 {l2_fail} 条 FAIL（不影响 AC-01，但建议修复）", file=sys.stderr)
    return 0
