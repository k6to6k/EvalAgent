"""从 `kb/wiki_zh` 生成**最小可跑样例** `benchmarks/demo-mini/`。

和 `make_public_bench.py` 的区别：那个出 500 篇 / 192 题的正式公开集；这个只出
20 篇 / 12 题，目标是让第一次接触项目的人**十分钟内看到一次真实评测数字**，
而不是送一份能宣称水位的基线。

产物分两部分：

    benchmarks/demo-mini/
        corpus.jsonl / queries.jsonl / qrels.jsonl / manifest.json / README.md
        kb_snapshot/          直接可安装的知识库（免编码）
            docs.jsonl
            chunks.jsonl
            vectors.npy       从 kb/wiki_zh/vectors.npy 按行抽取，同一模型产物
            meta.json

为什么把向量一起打包
--------------------
部署环境常常装不下嵌入模型（bge-base-zh 391 MB + torch 2 GB）。没有 vectors.npy
时，`bench_build_kb` 要先编码整个语料才能检索。这里把 wiki_zh 里现成的向量按块
抽出来随包发行，**装库不再需要模型**；查询侧仍需要模型（dense）或走 bm25。

    python scripts/make_demo_mini.py --queries 12 --docs 20 --seed 7
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KB = ROOT / "kb" / "wiki_zh"
DEFAULT_OUT = ROOT / "benchmarks" / "demo-mini"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _doc_of_chunk(chunk_id: str) -> str:
    return str(chunk_id).rsplit("_c", 1)[0]


def build(kb_dir: Path, out: Path, *, n_queries: int, n_docs: int, seed: int) -> dict:
    qa = _read_jsonl(kb_dir / "qa.jsonl")
    if not qa:
        raise SystemExit(f"{kb_dir / 'qa.jsonl'} 没有题目")

    rng = random.Random(seed)
    pool = sorted(qa, key=lambda r: str(r["qid"]))
    picked = rng.sample(pool, min(n_queries, len(pool)))

    queries: list[dict] = []
    qrels: list[dict] = []
    gold_docs: list[str] = []
    for row in sorted(picked, key=lambda r: str(r["qid"])):
        qid = str(row["qid"])
        queries.append({
            "query_id": qid,
            "question": str(row["question"]),
            "answerable": bool(row.get("answerable", True)),
            "type": str(row.get("type") or ""),
        })
        for chunk_id in row.get("gold_chunk_ids") or []:
            doc_id = _doc_of_chunk(chunk_id)
            if doc_id not in gold_docs:
                gold_docs.append(doc_id)
            qrels.append({"query_id": qid, "doc_id": doc_id, "grade": 2})

    if not gold_docs:
        raise SystemExit("题集没有 gold_chunk_ids，无法生成 qrels")
    if len(gold_docs) > n_docs:
        raise SystemExit(f"gold 文档 {len(gold_docs)} 篇已超过 n_docs={n_docs}，请调大 --docs")

    # 只用一遍扫 docs.jsonl：先收全量索引（doc_id → genre/标题），再取正文。
    doc_meta: dict[str, dict] = {}
    with (kb_dir / "docs.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            doc_meta[str(row.get("doc_id"))] = {
                "title": str(row.get("title") or ""),
                "genre": str(row.get("genre") or ""),
                "text": str(row.get("text") or ""),
                "url": (f"https://zh.wikipedia.org/wiki?curid={str(row.get('doc_id')).removeprefix('wiki_')}"
                        if str(row.get("doc_id", "")).startswith("wiki_") else ""),
            }

    missing = [d for d in gold_docs if d not in doc_meta]
    if missing:
        raise SystemExit(f"有 {len(missing)} 篇 gold 文档不在 docs.jsonl：{missing[:3]}")

    # 干扰项优先取同题材，让 20 篇的小池子仍有区分度；不够再随机补。
    n_distractors = max(0, n_docs - len(gold_docs))
    gold_genres = {doc_meta[d]["genre"] for d in gold_docs if doc_meta[d]["genre"]}
    same_genre = sorted(d for d, m in doc_meta.items()
                        if d not in gold_docs and m["genre"] in gold_genres)
    others = sorted(d for d in doc_meta if d not in gold_docs and d not in set(same_genre))
    distractors = rng.sample(same_genre, min(n_distractors, len(same_genre)))
    if len(distractors) < n_distractors:
        distractors += rng.sample(others, min(n_distractors - len(distractors), len(others)))

    selected = set(gold_docs) | set(distractors)
    corpus = [{"doc_id": d, "title": doc_meta[d]["title"],
               "text": doc_meta[d]["text"], "url": doc_meta[d]["url"]}
              for d in sorted(selected)]

    _write_jsonl(out / "corpus.jsonl", corpus)
    _write_jsonl(out / "queries.jsonl", queries)
    _write_jsonl(out / "qrels.jsonl", [r for r in qrels if r["doc_id"] in selected])

    # ---- 知识库快照：按 chunks.jsonl 的行序抽块，vectors.npy 用同一批行号 ----
    vectors = np.load(kb_dir / "vectors.npy", mmap_mode="r")
    chunks: list[dict] = []
    rows: list[int] = []
    idx = 0
    with (kb_dir / "chunks.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            if str(row.get("doc_id")) in selected:
                chunks.append(row)
                rows.append(idx)
            idx += 1
    if idx != vectors.shape[0]:
        raise SystemExit(f"chunks {idx} 行 与 vectors {vectors.shape[0]} 行不一致，先修知识库")
    if not chunks:
        raise SystemExit("选中的文档没有任何块")

    snap = out / "kb_snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    _write_jsonl(snap / "docs.jsonl", [{"doc_id": d, **{k: v for k, v in doc_meta[d].items()
                                                       if k in ("title", "text", "url")},
                                        "source": "wikipedia"}
                                       for d in sorted(selected)])
    _write_jsonl(snap / "chunks.jsonl", chunks)
    np.save(snap / "vectors.npy", np.asarray(vectors[rows], dtype=np.float32))

    kb_meta = {
        "name": "demo_mini",
        "title": f"Demo Mini（{len(selected)} 篇 / {len(chunks)} 块，随包发行）",
        "lang": "zh",
        "embedder": "bge-base-zh-v1.5（向量随包提供，建库无需模型）",
        "embedding_dim": int(vectors.shape[1]),
        "n_docs": len(selected),
        "n_chunks": len(chunks),
        "n_qa": len(queries),
        "chunk_size": 300,
        "chunk_overlap": 50,
        "top_k_default": 4,
        "origin": "make_demo_mini",
        "vectors_source": "kb/wiki_zh/vectors.npy（按块行号抽取，未重新编码）",
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (snap / "meta.json").write_text(json.dumps(kb_meta, ensure_ascii=False, indent=2),
                                    encoding="utf-8")

    manifest = {
        "name": out.name,
        "version": "1.0.0",
        "title": "Demo Mini：20 篇 / 12 题的最小可跑样例",
        "language": "zh",
        "license": "CC BY-SA 4.0",
        "source": "kb/wiki_zh（wikimedia/wikipedia 20231101.zh 快照，经 build_open_kb 清洗）",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "doc_count": len(corpus),
        "query_count": len(queries),
        "qrel_count": len(qrels),
        "gold_doc_count": len(gold_docs),
        "distractor_count": len(distractors),
        "doc_id_scheme": "wiki_<pageid>（维基百科页面 ID）",
        "max_grade": 2,
        "kb_snapshot": {
            "docs": len(selected),
            "chunks": len(chunks),
            "vectors": list(np.asarray(vectors[rows]).shape),
            "embedding": "bge-base-zh-v1.5 / 768d（随包，无需重编码）",
        },
        "evaluation": {
            "k": 10,
            "metrics": ["recall@5", "recall@10", "ndcg@10", "hit@10"],
            "note": "检索结果先按 doc_id 去重再截 k；grade≥2 视为相关。",
        },
        "sha256": {
            "corpus.jsonl": _sha256(out / "corpus.jsonl"),
            "queries.jsonl": _sha256(out / "queries.jsonl"),
            "qrels.jsonl": _sha256(out / "qrels.jsonl"),
            "kb_snapshot/chunks.jsonl": _sha256(snap / "chunks.jsonl"),
            "kb_snapshot/vectors.npy": _sha256(snap / "vectors.npy"),
        },
        "disclaimer": (
            "20 篇语料下 gold 占比远高于正式集（60% vs 37%），recall 会明显偏乐观。"
            "本包只用于验证“装库→检索→打分”链路是否跑通，不作为水位、SOTA 或对比依据。"),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 20 篇 / 12 题的最小可跑样例")
    ap.add_argument("--kb", default=str(DEFAULT_KB), help="源知识库目录")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    ap.add_argument("--queries", type=int, default=12, help="题目数")
    ap.add_argument("--docs", type=int, default=20, help="文档总数（含干扰项）")
    ap.add_argument("--seed", type=int, default=7, help="抽样种子，保证可复现")
    args = ap.parse_args()
    m = build(Path(args.kb), Path(args.out), n_queries=args.queries,
              n_docs=args.docs, seed=args.seed)
    print(json.dumps({k: m[k] for k in ("doc_count", "query_count", "qrel_count",
                                        "gold_doc_count", "distractor_count",
                                        "kb_snapshot")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
