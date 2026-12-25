"""`dataset`：基线包目录、校验与子集派生（EvalAgent 的 dataset.derive_subset）。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...datasets.subset import derive, list_subsets
from ...datasets.validator import BenchmarkError, load_benchmark


def _qids(args: argparse.Namespace) -> list[str]:
    qids: list[str] = []
    if getattr(args, "qids", ""):
        qids += [item.strip() for item in str(args.qids).split(",") if item.strip()]
    if getattr(args, "qids_file", ""):
        try:
            text = Path(args.qids_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise BenchmarkError(f"读不了题号文件 {args.qids_file}：{exc}") from exc
        qids += [line.strip() for line in text.splitlines()
                 if line.strip() and not line.strip().startswith("#")]
    return list(dict.fromkeys(qids))


def add_parser(sub) -> None:
    p = sub.add_parser("dataset", help="评测集：list / show / subset")
    dsub = p.add_subparsers(dest="action", required=True)

    lst = dsub.add_parser("list", help="列出基准包与已派生字集")
    lst.add_argument("--dir", default="benchmarks")
    lst.add_argument("--subsets", default="eval/subsets")
    lst.set_defaults(func=run)

    show = dsub.add_parser("show", help="查看一个基准包的 manifest 与校验结果")
    show.add_argument("path")
    show.set_defaults(func=run)

    subset = dsub.add_parser("subset", help="派生只换题、不换语料的子集")
    subset.add_argument("path", help="父基准包目录")
    subset.add_argument("--qids", default="", help="逗号分隔题号")
    subset.add_argument("--qids-file", default="", help="一行一个题号（# 开头为注释）")
    subset.add_argument("--out", default="eval/subsets")
    subset.add_argument("--reason", default="", help="派生原因（写进 manifest.subset）")
    subset.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.action == "list":
        from ...datasets.benchmark import load_benchmark as _load

        root = Path(args.dir)
        items = []
        for path in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
            if not (path / "manifest.json").is_file():
                continue
            try:
                items.append(_load(path).summary())
            except BenchmarkError as exc:
                items.append({"name": path.name, "error": str(exc)})
        print(json.dumps({"dir": str(root), "benchmarks": items,
                          "subsets": list_subsets(args.subsets)},
                         ensure_ascii=False, indent=2))
        return 0

    if args.action == "show":
        try:
            bench = load_benchmark(args.path)
        except BenchmarkError as exc:
            print(f"不合法：{exc}", file=sys.stderr)
            return 1
        print(json.dumps({"summary": bench.summary(),
                          "manifest": bench.manifest}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "subset":
        try:
            bench = load_benchmark(args.path)
            result = derive(bench, _qids(args), args.out, reason=args.reason)
        except BenchmarkError as exc:
            print(f"派生失败：{exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    raise SystemExit(f"未知 dataset action {args.action!r}")
