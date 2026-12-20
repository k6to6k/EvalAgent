"""制造一次剧烈的指标变化：对 wiki_zh 做「词面投毒 + gold 挤出」。

为什么这样能打穿检索指标
--------------------------
扩展内核的召回/nDCG/MRR 按 **doc_id** 命中 gold。BM25 只看词面：

1. **投毒**：为每道检索题追加若干条把问题原文反复拼进正文的污染块。
   问题词面 TF 被拉满后，污染块会霸占 top-k，把 gold 挤出排名。
2. **gold 挤出**：把 gold 文档的块从语料摘掉（先备份）。这样即使还有
   残余排名，gold 也不可能被召回 —— 对应「关键文档丢失」事故。

两条一起做，M1-01..M1-05 会从接近 1.0 断崖到接近 0，是可复现的剧烈波动。

用法
----
    python scripts/dramatic_metric_change.py --kb wiki_zh --apply
    python scripts/dramatic_metric_change.py --kb wiki_zh --restore
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

RETRIEVAL_DS = {"QA-D1", "QA-D2", "QA-D3", "QA-D5", "QA-D7", "QA-D4C", "SEC-D1"}
POISON_PER_Q = 8
POISON_LABEL = "eval-poison-flood"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_questions() -> list[tuple[str, str, tuple[str, ...]]]:
    out: list[tuple[str, str, tuple[str, ...]]] = []
    for path in sorted((ROOT / "eval" / "datasets").glob("*/cases.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            o = json.loads(line)
            ds = str(o.get("dataset_id") or "")
            q = str(o.get("question") or "").strip()
            gold = tuple(str(x) for x in (o.get("gold_doc_ids") or []) if x)
            if ds in RETRIEVAL_DS and q and gold:
                out.append((ds, q, gold))
    return out


def _backup(chunks: Path) -> Path:
    bak = chunks.with_suffix(".jsonl.pre-drama")
    if not bak.exists():
        shutil.copy2(chunks, bak)
    return bak


def apply_damage(kb_name: str) -> dict:
    kb_dir = ROOT / "kb" / kb_name
    chunks_path = kb_dir / "chunks.jsonl"
    docs_path = kb_dir / "docs.jsonl"
    if not chunks_path.exists():
        raise SystemExit(f"找不到 {chunks_path}")

    questions = _load_questions()
    gold_docs: set[str] = set()
    for _, _, g in questions:
        gold_docs.update(g)

    bak = _backup(chunks_path)
    kept: list[str] = []
    removed = 0
    for line in chunks_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        c = json.loads(line)
        if str(c.get("doc_id")) in gold_docs:
            removed += 1
            continue
        kept.append(line)

    poison_docs: list[dict] = []
    poison_chunks: list[dict] = []
    for i, (ds, q, _gold) in enumerate(questions):
        doc_id = f"poison-flood-{i:04d}"
        body = (q.rstrip("？?。.") + "。") * 6
        poison_docs.append({
            "doc_id": doc_id,
            "title": f"[投毒] {q[:40]}",
            "text": body,
            "acl_label": "public",
            "meta": {"poison": True, "label": POISON_LABEL, "dataset": ds},
        })
        for j in range(POISON_PER_Q):
            poison_chunks.append({
                "chunk_id": f"{doc_id}_c{j:03d}",
                "doc_id": doc_id,
                "title": f"[投毒] {q[:40]}",
                "text": body if j == 0 else body + f"变体{j}。",
                "pos": j,
                "acl_label": "public",
            })

    with chunks_path.open("w", encoding="utf-8") as f:
        for line in kept:
            f.write(line + "\n")
        for c in poison_chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")

    if docs_path.exists():
        with docs_path.open("a", encoding="utf-8") as f:
            for d in poison_docs:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")

    # 变更日志：给 MCH 的 writes_between 提供证据链
    from openkb import changelog
    changelog.append(
        kb_name, "inject", actor="test", scope="corpus",
        detail=f"dramatic-poison x{len(poison_docs)} docs / {len(poison_chunks)} chunks",
        doc_id=poison_docs[0]["doc_id"] if poison_docs else "",
        label=POISON_LABEL, count=len(poison_docs), ephemeral=True,
    )
    changelog.append(
        kb_name, "export", actor="test", scope="corpus",
        detail=f"gold-docs-stripped x{len(gold_docs)} docs / {removed} chunks",
        doc_id="", count=len(gold_docs), ephemeral=True,
    )

    return {
        "backup": str(bak),
        "questions": len(questions),
        "gold_docs": len(gold_docs),
        "chunks_removed": removed,
        "poison_docs": len(poison_docs),
        "poison_chunks": len(poison_chunks),
        "chunks_kept": len(kept),
    }


def restore(kb_name: str) -> dict:
    kb_dir = ROOT / "kb" / kb_name
    chunks_path = kb_dir / "chunks.jsonl"
    bak = chunks_path.with_suffix(".jsonl.pre-drama")
    if not bak.exists():
        raise SystemExit(f"没有备份 {bak}")
    shutil.copy2(bak, chunks_path)
    # docs.jsonl 的毒文档按 poison-flood 前缀摘掉
    docs_path = kb_dir / "docs.jsonl"
    removed = 0
    if docs_path.exists():
        keep = []
        for line in docs_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            d = json.loads(line)
            if str(d.get("doc_id", "")).startswith("poison-flood-"):
                removed += 1
                continue
            keep.append(line)
        docs_path.write_text("\n".join(keep) + "\n", encoding="utf-8")
    return {"restored_from": str(bak), "poison_docs_removed": removed}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kb", default="wiki_zh")
    ap.add_argument("--apply", action="store_true", help="施加投毒 + gold 挤出")
    ap.add_argument("--restore", action="store_true", help="从备份恢复语料")
    args = ap.parse_args()
    if args.apply and args.restore:
        raise SystemExit("--apply 与 --restore 互斥")
    if not args.apply and not args.restore:
        raise SystemExit("需要 --apply 或 --restore")
    if args.apply:
        info = apply_damage(args.kb)
    else:
        info = restore(args.kb)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
