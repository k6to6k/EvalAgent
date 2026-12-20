"""命令行入口：起一个 LlamaIndex 边车，对外只暴露 `/probe/v1`。

    python -m openkb_llama --corpus kb/wiki_zh --name llama_wiki_zh --port 8120
    python -m openkb_llama --corpus kb/demo_kb --mode docs --port 8121

`--mode nodes` 沿用现有 `chunks.jsonl` + `vectors.npy`（gold 不变，可与 RUN 对比）；
`--mode docs` 现场用 LlamaIndex 的 SentenceSplitter 切块再编码（完整口径，但切块边界会变）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="openkb_llama", description="LlamaIndex 边车（/probe/v1）")
    ap.add_argument("--corpus", default="kb/wiki_zh", help="语料目录（含 chunks/docs/vectors 或 .md）")
    ap.add_argument("--name", default="", help="库名（默认 llama_<目录名>）")
    ap.add_argument("--mode", default="nodes", choices=["nodes", "docs"],
                    help="nodes=沿用已有块与向量；docs=LlamaIndex 现场切块")
    ap.add_argument("--limit", type=int, default=0, help="只灌前 N 块/篇（调试用，0=全部）")
    ap.add_argument("--embed-model", default="models/bge-base-zh-v1.5")
    ap.add_argument("--chunk-size", type=int, default=300, help="仅 --mode docs 生效（字符数）")
    ap.add_argument("--chunk-overlap", type=int, default=50, help="仅 --mode docs 生效")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8120)
    ap.add_argument("--dry-run", action="store_true", help="只建库并打印统计，不起服务")
    args = ap.parse_args(argv)

    from openkb_llama.store import LlamaKB

    corpus = Path(args.corpus)
    if not corpus.is_absolute():
        corpus = ROOT / corpus
    if not corpus.exists():
        print(f"找不到语料目录：{corpus}", file=sys.stderr)
        return 2
    name = args.name or f"llama_{corpus.name}"

    t0 = time.time()
    kb = LlamaKB(
        name=name, corpus_dir=corpus, mode=args.mode, limit=args.limit,
        embed_model=args.embed_model, chunk_size=args.chunk_size,
        chunk_overlap=args.chunk_overlap,
    ).build()
    print(json.dumps({"event": "index_built", **kb.stats(),
                      "seconds": round(time.time() - t0, 1)}, ensure_ascii=False), flush=True)

    if args.dry_run:
        return 0

    from openkb_llama.app import create_app

    app = create_app(kb)
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
