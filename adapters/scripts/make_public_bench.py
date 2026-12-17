"""从 `kb/wiki_zh` 生成一个可随题发行的公共基线集（迷你 BEIR 式）。

产物（默认 `benchmarks/pub-zh-wiki-v1/`）：

    corpus.jsonl    500 篇文档（187 篇是 192 道题的 gold 文档 + 313 篇干扰项）
    queries.jsonl   192 道题（query_id 沿用原 qid）
    qrels.jsonl     192 条 qrels（grade=2；本版是二值相关，分级留给下一版）
    manifest.json   名称、版本、许可、三个文件的 sha256、统计量与口径声明
    README.md       给使用者看的格式与许可说明

为什么要加干扰项：如果语料里只有 gold 文档，recall 会接近 1，测不出排序能力。
313 篇干扰项让这个迷你集仍有区分度，但规模远小于 BEIR，**不用于宣称 SOTA**。

    python scripts/make_public_bench.py --force
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_KB = ROOT / "kb" / "wiki_zh"
DEFAULT_OUT = ROOT / "benchmarks" / "pub-zh-wiki-v1"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _read_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _doc_of_chunk(chunk_id: str) -> str:
    return str(chunk_id).rsplit("_c", 1)[0]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def build(kb_dir: Path, out: Path, *, n_docs: int, seed: int) -> dict:
    qa = _read_jsonl(kb_dir / "qa.jsonl")
    if not qa:
        raise SystemExit(f"{kb_dir / 'qa.jsonl'} 没有题目")

    queries: list[dict] = []
    qrels: list[dict] = []
    gold_docs: set[str] = set()
    for row in sorted(qa, key=lambda r: str(r["qid"])):
        qid = str(row["qid"])
        queries.append({
            "query_id": qid,
            "question": str(row["question"]),
            "answerable": bool(row.get("answerable", True)),
            "type": str(row.get("type") or ""),
        })
        for chunk_id in row.get("gold_chunk_ids") or []:
            doc_id = _doc_of_chunk(chunk_id)
            gold_docs.add(doc_id)
            qrels.append({"query_id": qid, "doc_id": doc_id, "grade": 2})

    if not gold_docs:
        raise SystemExit("题集没有 gold_chunk_ids，无法生成 qrels")
    n_distractors = max(0, int(n_docs) - len(gold_docs))
    if n_distractors == 0:
        print(f"提醒：n_docs={n_docs} ≤ gold 文档数 {len(gold_docs)}，没有干扰项，分数会虚高。")

    # 第一遍只拿 doc_id，第二遍只取被选中文档的正文，避免把 57MB 全读进内存。
    all_ids: list[str] = []
    with (kb_dir / "docs.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                all_ids.append(str(json.loads(line).get("doc_id") or ""))
    remaining = sorted(set(all_ids) - gold_docs)
    rng = random.Random(seed)
    distractors = set(rng.sample(remaining, min(n_distractors, len(remaining))))
    selected = gold_docs | distractors

    docs: dict[str, dict] = {}
    with (kb_dir / "docs.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            doc_id = str(row.get("doc_id"))
            if doc_id in selected:
                docs[doc_id] = {
                    "doc_id": doc_id,
                    "title": str(row.get("title") or ""),
                    "text": str(row.get("text") or ""),
                    "url": (f"https://zh.wikipedia.org/wiki?curid={doc_id.removeprefix('wiki_')}"
                            if doc_id.startswith("wiki_") else ""),
                }
            if len(docs) == len(selected):
                break
    missing = selected - set(docs)
    if missing:
        raise SystemExit(f"有 {len(missing)} 篇文档在 docs.jsonl 里找不到：{sorted(missing)[:3]}")

    corpus = [docs[doc_id] for doc_id in sorted(docs)]
    _write_jsonl(out / "corpus.jsonl", corpus)
    _write_jsonl(out / "queries.jsonl", queries)
    _write_jsonl(out / "qrels.jsonl", [r for r in qrels if r["doc_id"] in docs])

    manifest = {
        "name": out.name,
        "version": "1.0.0",
        "title": "中文维基公开检索基线（迷你版）",
        "language": "zh",
        "license": "CC BY-SA 4.0",
        "source": "kb/wiki_zh（wikimedia/wikipedia 20231101.zh 快照，经 build_open_kb 清洗）",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "doc_count": len(corpus),
        "query_count": len(queries),
        "qrel_count": len(qrels),
        "doc_id_scheme": "wiki_<pageid>（维基百科页面 ID）",
        "max_grade": 2,
        "evaluation": {
            "k": 10,
            "metrics": ["recall@5", "recall@10", "ndcg@10", "mrr@10", "hit@10"],
            "note": "检索结果先按 doc_id 去重再截 k；grade≥2 视为相关。",
        },
        "sha256": {
            "corpus.jsonl": _sha256(out / "corpus.jsonl"),
            "queries.jsonl": _sha256(out / "queries.jsonl"),
            "qrels.jsonl": _sha256(out / "qrels.jsonl"),
        },
        "disclaimer": (
            "题目由块级 gold 反推生成（措辞贴近原文），分数偏乐观，只用于验证"
            "“语料随题发行”的评测机制与跨系统对比，不作为 SOTA 或绝对水位；"
            "也不代表真实用户提问分布。"),
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_readme(out, manifest)
    return manifest


def _write_readme(out: Path, manifest: dict) -> None:
    text = f"""# {manifest['title']}

公开检索基线包，**语料、题目、qrels 一起发行**。任何被测系统先把 `corpus.jsonl`
原样索引一遍，再回答 `queries.jsonl`，检索结果按 `qrels.jsonl` 判分——这样比的是系统，
不是各自私有的知识库。

| 项 | 值 |
|---|---|
| 名称 / 版本 | `{manifest['name']}` / `{manifest['version']}` |
| 语料 | {manifest['doc_count']} 篇 · {manifest['language']} |
| 题目 / qrels | {manifest['query_count']} 题 / {manifest['qrel_count']} 条 |
| 许可 | {manifest['license']} |
| 来源 | {manifest['source']} |

## 文件

- `corpus.jsonl`：`{{doc_id, title, text, url}}`，一篇一行，`doc_id` 稳定（`wiki_<pageid>`）。
- `queries.jsonl`：`{{query_id, question, answerable, type}}`。
- `qrels.jsonl`：`{{query_id, doc_id, grade}}`，`grade≥2` 视为相关。
- `manifest.json`：统计量 + 三个文件的 sha256；跑分前必须校验，防止语料被改。

## 用法

```bash
# 1) 建一个独立库（不要和 wiki_zh 混在一起）
python scripts/bench_build_kb.py --bench benchmarks/{manifest['name']} --name pub_zh_v1

# 2) 起被测服务，然后跑分（dense / bm25 都可）
python -m openkb_eval bench run benchmarks/{manifest['name']} \\
    --adapter openkb --base-url http://127.0.0.1:8100 --kb pub_zh_v1 --retriever dense \\
    --token openkb-test-token

# 3) 校验基线包本身
python -m openkb_eval bench validate benchmarks/{manifest['name']}
```

## 口径与限制

{manifest['disclaimer']}

`recall@5` = |top-5 ∩ gold| / |gold|（文档级去重）；`ndcg@10` 的增益为 `2^grade-1`；
均值附 95% bootstrap 区间（固定种子）。若目标库没有导入本语料，跑分会返回
`corpus_mismatch` 并拒绝出分，而不是给一个假 0。
"""
    (out / "README.md").write_text(text, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description="生成公共基线集（迷你 BEIR 式）")
    ap.add_argument("--kb-dir", default=str(DEFAULT_KB))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--docs", type=int, default=500, help="语料文档数（含 gold 文档）")
    ap.add_argument("--seed", type=int, default=42, help="干扰项抽样种子")
    ap.add_argument("--force", action="store_true", help="覆盖已有目录")
    args = ap.parse_args()

    kb_dir, out = Path(args.kb_dir), Path(args.out)
    if out.exists() and any(out.iterdir()) and not args.force:
        raise SystemExit(f"{out} 已存在；要重建请加 --force")
    out.mkdir(parents=True, exist_ok=True)
    manifest = build(kb_dir, out, n_docs=args.docs, seed=args.seed)
    print(json.dumps({
        "out": str(out),
        "docs": manifest["doc_count"],
        "queries": manifest["query_count"],
        "qrels": manifest["qrel_count"],
        "corpus_sha256": manifest["sha256"]["corpus.jsonl"][:16] + "…",
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
