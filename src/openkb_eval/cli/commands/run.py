"""`run`：在目标系统上执行补测（EvalAgent 的 run.evaluate_subset）。

一期只做 `run subset`：从现有基线派生题号子集 → 加载适配器 → 跑分 → 写基线报告
→ 自动导出 `B:` 快照。**不覆盖历史 RUN**，也不改父基准包。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...datasets.benchmark import evaluate
from ...datasets.benchmark import write_report as write_bench_report
from ...datasets.subset import derive
from ...datasets.validator import BenchmarkError, load_benchmark
from ...report import snapshot
from ..common import add_adapter_args, build_adapter


def _qids(args: argparse.Namespace) -> list[str]:
    qids: list[str] = []
    if args.qids:
        qids += [item.strip() for item in str(args.qids).split(",") if item.strip()]
    if args.qids_file:
        try:
            text = Path(args.qids_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise BenchmarkError(f"读不了题号文件 {args.qids_file}：{exc}") from exc
        qids += [line.strip() for line in text.splitlines()
                 if line.strip() and not line.strip().startswith("#")]
    return list(dict.fromkeys(qids))


def add_parser(sub) -> None:
    p = sub.add_parser("run", help="执行评测：subset 补测")
    rsub = p.add_subparsers(dest="action", required=True)
    s = rsub.add_parser("subset", help="对指定题号补测一次（派生临时子集）")
    s.add_argument("path", help="父基准包目录，如 benchmarks/pub-zh-wiki-v1")
    s.add_argument("--qids", default="", help="逗号分隔题号")
    s.add_argument("--qids-file", default="", help="一行一个题号（# 开头为注释）")
    s.add_argument("--subset-out", default="eval/subsets", help="派生子集目录")
    s.add_argument("--reason", default="", help="补测原因（写进子集 manifest）")
    add_adapter_args(s)
    s.add_argument("--k", type=int, default=10)
    s.add_argument("--fetch-k", dest="fetch_k", type=int, default=0)
    s.add_argument("--retriever", default="")
    s.add_argument("--limit", type=int, default=0, help="子集内只跑前 N 题")
    s.add_argument("--workers", type=int, default=1)
    s.add_argument("--label", default="")
    s.add_argument("--out", default=str(Path("eval") / "benchmarks"))
    s.add_argument("--home", default="", help="快照根目录（默认 eval/）")
    s.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.action != "subset":
        raise SystemExit(f"未知 run action {args.action!r}")
    try:
        parent = load_benchmark(args.path)
        subset = derive(parent, _qids(args), args.subset_out, reason=args.reason)
        bench = load_benchmark(subset["path"])
    except BenchmarkError as exc:
        print(f"补测失败：{exc}", file=sys.stderr)
        return 1

    adapter = build_adapter(args)
    try:
        def progress(i: int, n: int, qid: str) -> None:
            if i % 20 == 0 or i == n:
                print(f"  [{i}/{n}] {qid}", file=sys.stderr)

        result = evaluate(bench, adapter, k=args.k, fetch_k=args.fetch_k,
                          retriever=args.retriever or None, limit=args.limit,
                          progress=progress, workers=args.workers)
    except Exception as exc:  # noqa: BLE001 - 网络/适配器错误给可读原因
        print(f"补测跑分失败：{exc}", file=sys.stderr)
        return 2
    finally:
        adapter.close()

    result["subset"] = {
        "name": subset["name"],
        "of": parent.name,
        "qids": subset["qids"],
        "reason": args.reason,
        "path": subset["path"],
    }
    label = args.label or f"{getattr(adapter, 'name', 'system')}-subset"
    try:
        paths = write_bench_report(result, Path(args.out), label=label)
    except NotImplementedError:
        # 报告层已骨架化（R1 未实现）。补测本身仍有效，只是不出报告文件。
        paths = {"skipped": "报告层待实现（report/r1_ci.py 骨架）"}
    try:
        exported = snapshot.export(args.out, home=args.home or None, source="bench")
    except Exception as exc:  # noqa: BLE001 - 快照尽力而为，不吞跑分结果
        exported = {"error": f"{type(exc).__name__}: {exc}"}
    info = result["run"]
    print(json.dumps({
        "subset": {k: subset[k] for k in ("name", "path", "reused")},
        "benchmark": result["benchmark"]["name"],
        "status": info["status"],
        "n_queries": info["n_queries"],
        "n_ok": info.get("n_ok"),
        "n_failed": info.get("n_failed"),
        "usable": info.get("usable"),
        "metrics": {k: v["value"] for k, v in result["metrics"].items()},
        "paths": paths,
        "snapshots": exported,
    }, ensure_ascii=False, indent=2))
    return 0 if info["status"] == "ok" else 2
