"""跑一次指标，但**经过探针**（HTTP）而不是进程内直调。

    python scripts/metrics_run_adapter.py --adapter openkb --base-url http://127.0.0.1:8120 \\
        --kb llama_wiki_zh --qa kb/wiki_zh/qa.jsonl

和 `metrics_run.py` 的区别只有数据来源：
  * `metrics_run.py`：进程内调 `kbstore`（离线对账用，见交付说明里的遗留项）；
  * 本脚本：走 `BaseAdapter` 的 retrieve/query，即**评测器唯一允许的通道**（设计 §2.2）。

指标计算、灯规则、RUN 记录落盘全部复用 `openkb_eval.metrics` / `runs`，口径完全一致，
所以两条路径跑同一套题、同一个库，数字应当对得上；对不上就说明探针层有信息损失。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openkb import config  # noqa: E402
from openkb_eval import metrics  # noqa: E402
from openkb_eval.engine import evidence as runs  # noqa: E402
from openkb_eval.adapters.generic_http import HTTPJSONAdapter  # noqa: E402
from openkb_eval.adapters.reference.openkb import OpenKBAdapter  # noqa: E402

_LIGHT = {"green": "绿", "yellow": "黄", "red": "红", "observe": "观察",
          "trend": "趋势", "na": "—"}


def _load_yaml(path: str) -> dict:
    import yaml

    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def build_adapter(args: argparse.Namespace, cfg: dict):
    token = args.token or os.environ.get("OPENKB_EVAL_PROBE_TOKEN", "")
    if not token and args.adapter == "openkb":
        # 本机默认令牌：与被测库同一份 config.yaml（远程系统请显式传 --token）
        token = str((cfg.get("probe") or {}).get("token") or "")
    if args.adapter == "openkb":
        return OpenKBAdapter(args.base_url, token=token, kb=args.kb or None)
    if args.adapter == "httpjson":
        if not args.config:
            raise SystemExit("--adapter httpjson 需要 --config")
        return HTTPJSONAdapter(_load_yaml(args.config), token=token or None)
    raise SystemExit(f"未知适配器 {args.adapter!r}（openkb | httpjson）")


def fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:.3f}"


def main(argv: list[str] | None = None) -> int:
    cfg = config.load()
    ap = argparse.ArgumentParser(description="经探针跑一次指标，落一条 RUN 记录")
    ap.add_argument("--adapter", default="openkb", choices=["openkb", "httpjson"])
    ap.add_argument("--base-url", default="http://127.0.0.1:8100")
    ap.add_argument("--token", default="")
    ap.add_argument("--kb", default="", help="被测库名（openkb 适配器用，作为 X-OpenKB-KB）")
    ap.add_argument("--config", default="", help="httpjson 适配器配置路径")
    ap.add_argument("--qa", default="", help="题集路径，默认 kb/<kb>/qa.jsonl")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 题")
    ap.add_argument("--mode", default="extract", choices=["extract", "none"])
    ap.add_argument("--out", default="eval/runs")
    ap.add_argument("--no-save", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    adapter = build_adapter(args, cfg)
    try:
        return _run(args, adapter, cfg)
    finally:
        adapter.close()


def _run(args: argparse.Namespace, adapter, cfg: dict) -> int:
    import json

    qa_path = Path(args.qa) if args.qa else (config.ROOT / "kb" / args.kb / "qa.jsonl")
    if not qa_path.exists():
        print(f"找不到题集：{qa_path}", file=sys.stderr)
        return 2
    items = [json.loads(line) for line in qa_path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    if args.limit:
        items = items[: args.limit]

    manifest = adapter.capability()
    reachable, _na = manifest.metrics()
    top_k = max(metrics.K_BY_METRIC.values())

    audit = adapter.audit(["corpus_stats", "embedding_version"]) \
        if manifest.supports("audit") else None
    emb = (audit.get("embedding_version") if audit else None) or {}
    stats = (audit.get("corpus_stats") if audit else None) or {}
    collections = [{
        "name": args.kb or adapter.name,
        "model": Path(str(emb.get("model_name") or "bge-base-zh-v1.5")).name,
        "dim": emb.get("dim"),
        "chunks": stats.get("n_chunks") or stats.get("entries"),
    }]

    k5 = metrics.K_BY_METRIC["M1-04"]
    cache: dict[str, list[dict]] = {}

    def retrieve(item: dict, k: int) -> list[dict]:
        # 同一题的多个指标共用一次检索（与 metrics_run.py 同一套缓存口径）：
        # 每条指标各发一次 HTTP 既慢，也会把"同一问题不同 K"的抖动带进结果。
        qid = str(item.get("qid"))
        if qid not in cache:
            result = adapter.retrieve(str(item["question"]), k=int(top_k))
            cache[qid] = [c.to_dict() for c in result.chunks]
        return cache[qid][: int(k)]

    def answer(item: dict) -> dict:
        result = adapter.query(str(item["question"]))
        return {"answer": result.answer,
                "citations": [c.doc_id for c in result.citations],
                "abstained": bool(result.refusal)}

    t0 = time.time()
    computed = metrics.compute(
        items, retrieve=retrieve,
        answer=answer if args.mode == "extract" else None,
        capability=manifest, collections=collections, corpus=stats or None)
    elapsed = time.time() - t0

    dataset = {"path": str(qa_path), "sha256": runs.file_sha256(qa_path), "n": len(items),
               "by_type": dict(Counter(str(q.get("type") or "") for q in items))}
    system = {"name": f"adapter:{args.adapter}", "base_url": args.base_url,
              "kb": args.kb or None, "retriever": "dense", "answer_mode": args.mode,
              "k_map": metrics.K_BY_METRIC, "top_k_retrieval": top_k,
              "reachable_metrics": len(reachable)}
    versions = {"embed_model": collections[0]["model"], "dim": collections[0]["dim"],
                "chunk_size": stats.get("chunk_size"),
                "probe_version": manifest.probe_version}

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = config.ROOT / out_dir
    run_id = runs.next_run_id(out_dir)
    observations = {"elapsed_s": round(elapsed, 1),
                    "mean_ms_per_question": round(elapsed * 1000 / max(len(items), 1), 1),
                    "transport": "http_probe"}
    record = runs.build(run_id=run_id,
                        kb={"name": args.kb or adapter.name, "n_docs": stats.get("n_docs"),
                            "n_chunks": stats.get("n_chunks") or stats.get("entries"),
                            "lang": "zh"},
                        dataset=dataset, system=system, versions=versions,
                        computed=computed, observations=observations)

    if not args.quiet:
        print(f"[{run_id}] {len(items)} 题 · {system['name']} · {args.mode} · {elapsed:.1f}s")
        for m in record["metrics"]:
            if m["light"] == "na":
                continue
            ci = m.get("ci") or {}
            ci_text = "—" if ci.get("low") is None else f"[{ci['low']:.3f},{ci['high']:.3f}]"
            print(f"  {m['mid']} {m['name']:<22} {fmt(m['value'])} {ci_text} "
                  f"{_LIGHT[m['light']]:<2} {m.get('light_reason') or ''}")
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
