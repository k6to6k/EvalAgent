"""跑一次指标：知识库 + 题集 → 指标 + 灯 → eval/runs/RUN-….json/.md。

    python scripts/metrics_run.py --kb wiki_zh
    python scripts/metrics_run.py --kb wiki_zh --retriever bm25 --no-save

口径说明：本脚本按页面原型口径算指标，不做文本重叠（em/f1）基线
规则指标（文档级 recall@K、目标线、红黄灯、N/A 原因），产物是 RUN 记录而不是一次性打印。

在进程内直接调 kbstore / generate，不经过 HTTP；同一套 compute 也能喂适配器返回的
`Chunk`（字段名一致：chunk_id / doc_id / rank）。
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import config, generate, kbstore, probe  # noqa: E402
# 指标实现已切到组员的引擎；编排层是我们自己写的那层（只接检索类）。
from openkb_eval.metric_driver.orchestrator import compute as compute_metrics  # noqa: E402
from openkb_eval.metric_driver.stats_rules import K_BY_METRIC  # noqa: E402
from openkb_eval.engine import evidence as runs  # noqa: E402
from openkb_eval.probes.capability import CapabilityManifest  # noqa: E402

_LIGHT = {"green": "绿", "yellow": "黄", "red": "红", "observe": "观察",
          "trend": "趋势", "na": "—"}


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.3f}"


def main(argv: list[str] | None = None) -> int:
    cfg = config.load()
    ap = argparse.ArgumentParser(description="按原型口径算一次指标，落一条 RUN 记录")
    ap.add_argument("--kb", default="wiki_zh", help="知识库名，默认 wiki_zh")
    ap.add_argument("--retriever", default=cfg["retrieval"]["retriever"],
                    choices=["dense", "bm25"])
    ap.add_argument("--mode", default="extract", choices=["extract", "none"],
                    help="答案侧：extract 才算引用类指标，none 只看检索")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 题（调试用）")
    ap.add_argument("--out", default="eval/runs", help="RUN 记录目录，默认 eval/runs")
    ap.add_argument("--no-save", action="store_true", help="只打印，不落盘")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    kb = kbstore.get_kb(args.kb)
    if not kb.qa:
        print(f"{args.kb} 没有 qa.jsonl，先出题（scripts/qa_tool.py）", file=sys.stderr)
        return 2
    items = kb.qa[:args.limit] if args.limit else kb.qa

    top_k = max(K_BY_METRIC.values())
    cache: dict[str, list[dict]] = {}

    def search(item: dict) -> list[dict]:
        qid = str(item.get("qid"))
        if qid not in cache:
            cache[qid] = kbstore.search(kb, str(item["question"]),
                                        retriever=args.retriever, top_k=top_k)
        return cache[qid]

    def retrieve(item: dict, k: int) -> list[dict]:
        return search(item)[:k]

    acfg = cfg.get("answer") or {}
    k5 = K_BY_METRIC["M1-04"]

    def answer(item: dict) -> dict:
        out = generate.extract(kb, str(item["question"]), search(item)[:k5],
                               max_sentences=int(acfg.get("max_sentences", 3)),
                               threshold=float(acfg.get("abstain_threshold", 0.0)))
        return {"answer": out["answer"], "citations": out["citations"],
                "abstained": out["abstained"]}

    payload = probe.capability_data(kb)
    manifest = CapabilityManifest.from_payload(payload)
    collections = [{
        "name": kb.name,
        "model": Path(str(kb.meta.get("embed_model_local") or kb.embed_model)).name,
        "dim": kb.dim,
        "chunks": len(kb.chunks),
    }]

    t0 = time.time()
    computed = compute_metrics(
        items, retrieve=retrieve,
        answer=answer if args.mode == "extract" else None,
        capability=manifest, collections=collections, corpus=kb.summary(),
        # 本地 KB 路径没有探针审计快照，资产类按缺材料给 N/A
        audit=None)
    elapsed = time.time() - t0

    qa_path = kb.root / "qa.jsonl"
    dataset = {"path": str(qa_path), "sha256": runs.file_sha256(qa_path),
               "n": len(items), "by_type": dict(Counter(str(q.get("type") or "")
                                                        for q in items))}
    system = {"name": "in-process", "retriever": args.retriever,
              "answer_mode": args.mode, "k_map": K_BY_METRIC,
              "top_k_retrieval": top_k}
    versions = {"embed_model": collections[0]["model"], "dim": kb.dim,
                "chunk_size": kb.meta.get("chunk_size"),
                "probe_version": payload.get("probe_version")}

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    run_id = runs.next_run_id(out_dir)
    observations = {"elapsed_s": round(elapsed, 1),
                    "mean_ms_per_question": round(elapsed * 1000 / max(len(items), 1), 1)}
    record = runs.build(run_id=run_id, kb={"name": kb.name, **kb.summary()},
                        dataset=dataset, system=system, versions=versions,
                        computed=computed, observations=observations)

    if not args.quiet:
        print(f"[{run_id}] {len(items)} 题 · {args.retriever} · {args.mode} · "
              f"{elapsed:.1f}s")
        for m in record["metrics"]:
            if m["light"] == "na":
                continue
            ci = m.get("ci") or {}
            ci_text = "—" if ci.get("low") is None else f"[{ci['low']:.3f},{ci['high']:.3f}]"
            target = "—" if m["target"] is None else (
                f"{'>=' if m['direction'] == '>=' else '<='}{m['target']:.2f}")
            print(f"  {m['mid']} {m['name']:<22} {_fmt(m['value'])} {ci_text} "
                  f"{target} {_LIGHT[m['light']]:<2} {m.get('light_reason') or ''}")
        na = [m["mid"] for m in record["metrics"] if m["light"] == "na"]
        print(f"  N/A {len(na)} 条：{'、'.join(na)}")

    if args.no_save:
        print("（--no-save：没有落盘）")
        return 0
    paths = runs.save(record, out_dir)
    print(f"已写入 {paths['md']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
