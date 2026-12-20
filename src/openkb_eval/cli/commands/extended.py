"""`extended`：扩展指标内核（移植自本地版的确定性指标）。

    openkb-eval extended list
    openkb-eval extended recall --adapter openkb --base-url http://127.0.0.1:8100 \
        --benchmark benchmarks/pub-zh-wiki-v1 --dataset QA-D1

``list`` 列出全部已移植指标及其编号、前置条件与当前是否可算。

``recall`` 在真实适配器上跑检索类扩展指标（同域/跨域/多跳/汇总召回 + nDCG），
用**比原生引擎更严**的判定：逐题文档级去重、gold 一致性核对、
多跳 K 与跳数绑定、汇总卷源题对账。结果按本仓的灯规则输出。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ...metric_driver.legacy_adapter import to_retrieval_sample
from ...metric_driver.mapping import EXTENDED_METRICS
from ...metric_driver.orchestrator import compute_extended
from ..common import add_adapter_args, build_adapter


def add_parser(sub) -> None:
    p = sub.add_parser("extended", help="扩展指标内核：已移植的确定性指标")
    esub = p.add_subparsers(dest="action", required=True)

    elist = esub.add_parser("list", help="列出已移植指标")
    elist.set_defaults(func=run)

    erec = esub.add_parser("recall", help="在适配器上跑检索类扩展指标")
    erec.add_argument("--benchmark", required=True, help="benchmarks/<name>/ 目录")
    add_adapter_args(erec)
    erec.add_argument("--dataset", default="QA-D1",
                       help="题库编号：QA-D1 同域 / QA-D2 跨域 / QA-D3 多跳 / QA-D7 汇总")
    erec.add_argument("--k", type=int, default=5, help="检索 K（QA-D3 按跳数自动取 10/20）")
    erec.add_argument("--limit", type=int, default=0, help="只跑前 N 题")
    erec.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    if args.action == "list":
        rows = []
        for m in EXTENDED_METRICS:
            rows.append({
                "semantic": m.semantic,
                "mid": m.mid,
                "name": m.name,
                "tier": m.tier,
                "probes": list(m.probes),
                "computable": m.computable,
                "missing": m.missing or None,
            })
        print(json.dumps({"count": len(rows), "metrics": rows},
                         ensure_ascii=False, indent=2))
        return 0

    if args.action == "recall":
        return _run_recall(args)

    raise SystemExit(f"未知 extended action {args.action!r}")


def _run_recall(args: argparse.Namespace) -> int:
    from ...datasets.benchmark import BenchmarkError, load_benchmark

    try:
        bench = load_benchmark(Path(args.benchmark))
    except BenchmarkError as exc:
        print(f"基线包不合法：{exc}", file=sys.stderr)
        return 2

    dataset = args.dataset
    semantic = {
        "QA-D1": "recall_in_domain",
        "QA-D2": "recall_cross_domain",
        "QA-D3": "recall_multi_hop",
        "QA-D7": "recall_summary",
    }.get(dataset)
    if semantic is None:
        print(f"未知题库编号 {dataset!r}；可选：QA-D1 / QA-D2 / QA-D3 / QA-D7", file=sys.stderr)
        return 2

    adapter = build_adapter(args)
    samples = []
    failures = []
    queries = bench.queries[:args.limit] if args.limit else bench.queries
    try:
        for query in queries:
            gold_map = bench.gold(query.query_id)
            try:
                result = adapter.retrieve(query.question, k=max(args.k, 10))
            except Exception as exc:  # noqa: BLE001 - 单题失败不中断整批
                failures.append({"query_id": query.query_id,
                                 "error": f"{type(exc).__name__}: {exc}"[:200]})
                continue
            samples.append(to_retrieval_sample(
                case_id=query.query_id,
                dataset_id=dataset,
                track="PUBLIC",
                gold_doc_ids=tuple(sorted(gold_map)),
                relevance_grades=dict(gold_map),
                result=result,
                evaluation_k=args.k,
                hop_count=2 if dataset == "QA-D3" else None,
                gold_chain_verified=dataset == "QA-D3",
                source_verified=dataset == "QA-D7",
            ))
    finally:
        adapter.close()

    out = {
        "benchmark": bench.summary().get("name"),
        "dataset": dataset,
        "metric": semantic,
        "n_queries": len(queries),
        "n_ok": len(samples),
        "n_failed": len(failures),
    }
    try:
        out["recall"] = compute_extended(semantic, samples, dataset_id=dataset)
        out["ndcg"] = compute_extended("ndcg", samples)
    except Exception as exc:  # noqa: BLE001 - 指标不可算要给原因而非崩掉
        out["recall"] = {"value": None, "na_reason": f"{type(exc).__name__}: {exc}"[:200]}
        out["ndcg"] = {"value": None, "na_reason": f"{type(exc).__name__}: {exc}"[:200]}
    if failures:
        out["failures"] = failures[:20]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if samples else 2
