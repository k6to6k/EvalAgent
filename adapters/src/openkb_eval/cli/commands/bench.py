"""`bench`：公共基线集 list / validate / run。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...datasets.benchmark import BenchmarkError, evaluate, load_benchmark
from ...datasets.benchmark import write_report as write_bench_report
from ...report.metric_log import record_change
from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("bench", help="公共基线集：validate / run / list")
    bsub = p.add_subparsers(dest="action", required=True)

    blist = bsub.add_parser("list", help="列出 benchmarks/ 下的基线包")
    blist.add_argument("--dir", default="benchmarks")
    blist.set_defaults(func=run)

    bval = bsub.add_parser("validate", help="校验语料/题目/qrels 与指纹")
    bval.add_argument("path", help="benchmarks/<name>/ 目录")
    bval.set_defaults(func=run)

    brun = bsub.add_parser("run", help="在目标系统上跑基线集并出报告")
    brun.add_argument("path", help="benchmarks/<name>/ 目录")
    add_adapter_args(brun)
    brun.add_argument("--k", type=int, default=10)
    brun.add_argument("--fetch-k", dest="fetch_k", type=int, default=0,
                      help="向适配器多取几条再去重截断（默认等于 k）")
    brun.add_argument("--retriever", default="", help="dense / bm25（适配器支持时透传）")
    brun.add_argument("--limit", type=int, default=0, help="只跑前 N 题（冒烟用）")
    brun.add_argument("--workers", type=int, default=1,
                      help="并发跑题数（默认 1；外部 SUT 慢时调到 4–16，单题耗时仍分别记录）")
    brun.add_argument("--label", default="", help="报告里的系统标签")
    brun.add_argument("--out", default=str(Path("eval") / "benchmarks"))
    brun.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.action == "list":
        root = Path(args.dir)
        items = []
        for path in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
            if not (path / "manifest.json").is_file():
                continue
            try:
                items.append(load_benchmark(path).summary())
            except BenchmarkError as exc:
                items.append({"name": path.name, "error": str(exc)})
        print(json.dumps({"dir": str(root), "items": items}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "validate":
        try:
            bench = load_benchmark(args.path)
        except BenchmarkError as exc:
            print(f"不合法：{exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, **bench.summary()}, ensure_ascii=False, indent=2))
        return 0

    if args.action == "run":
        try:
            bench = load_benchmark(args.path)
        except BenchmarkError as exc:
            print(f"基线包不合法：{exc}", file=sys.stderr)
            return 2
        adapter = build_adapter(args)
        try:
            def progress(i: int, n: int, qid: str) -> None:
                if i % 20 == 0 or i == n:
                    print(f"  [{i}/{n}] {qid}", file=sys.stderr)

            result = evaluate(bench, adapter, k=args.k, fetch_k=args.fetch_k,
                              retriever=args.retriever or None, limit=args.limit,
                              progress=progress, workers=args.workers)
        except Exception as exc:  # noqa: BLE001 - 网络/适配器错误统一给出可读原因
            print(f"跑分失败：{exc}", file=sys.stderr)
            return 2
        finally:
            adapter.close()
        label = args.label or f"{getattr(adapter, 'name', 'system')}-{args.retriever or 'default'}"
        paths = write_bench_report(result, Path(args.out), label=label)
        # 指标变化日志：与上一次同 (kb, adapter, benchmark 版本) 的 RUN 对比，
        # 把差值和窗口内被测系统的变更事件写成一条 MCH-… 记录。失败不影响跑分。
        try:
            change = record_change(result, Path(args.out))
        except Exception as exc:  # noqa: BLE001 - 指标日志尽力而为
            print(f"指标变化日志未写入：{type(exc).__name__}: {exc}", file=sys.stderr)
            change = None
        run_info = result["run"]
        print(json.dumps({
            "benchmark": result["benchmark"]["name"],
            "system": label,
            "status": run_info["status"],
            "reason": run_info["reason"],
            "corpus_overlap": run_info["corpus_overlap"],
            "n_queries": run_info["n_queries"],
            "n_ok": run_info.get("n_ok"),
            "n_failed": run_info.get("n_failed"),
            "usable": run_info.get("usable"),
            "metrics": {k: v["value"] for k, v in result["metrics"].items()},
            "metric_change": ({"event_id": change["event_id"], "delta": change["delta"],
                               "n_writes": change["n_writes"]} if change else None),
            "paths": paths,
        }, ensure_ascii=False, indent=2))
        if run_info["status"] != "ok":
            print(f"\n拒绝出分：{run_info['reason']}", file=sys.stderr)
            return 2
        return 0

    raise SystemExit(f"未知 bench action {args.action!r}")
