"""把另一个库里的评测字段与夹具文档并入目标库，让指标重新可算。

    python scripts/enrich_kb.py --target kb/wiki_zh --source <demo_kb> \
        --copy-fields --append-source-only

为什么需要它：两个库可能含**同一批文章**（同 doc_id、正文逐字节相同），但字段齐不齐不一样。
`acl_label` 决定越权类指标能不能算，`updated_at` 决定语料健康度能不能算，
PII 夹具文档决定泄漏率是不是真的测了。换库时这些不跟过来，指标会静默变成 N/A 或 0 ——
**0 比 N/A 更危险**：看起来像"没有问题"，其实是"没有东西可测"。

两条动作，互不覆盖：
  --copy-fields        同 doc_id 且正文相同 → 只补目标**缺**的字段（已有的一律不动）
  --append-source-only 源库有、目标没有的 doc_id → 连块带向量整体追加
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _read_jsonl(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _sha(text: str) -> str:
    return hashlib.sha256(str(text or "").strip().encode()).hexdigest()


#: 只搬"元数据"字段，不碰正文。正文一致是前提，不是被覆盖的对象。
META_FIELDS = ("acl_label", "updated_at", "stale_sensitive", "genre", "topic")


def main() -> int:
    ap = argparse.ArgumentParser(description="把源库的评测字段/夹具文档并入目标库")
    ap.add_argument("--target", required=True, help="要被补的库（就地修改）")
    ap.add_argument("--source", required=True, help="字段来源库")
    ap.add_argument("--copy-fields", action="store_true", help="同 doc_id 且正文相同 → 补齐缺失字段")
    ap.add_argument("--append-source-only", action="store_true", help="追加源库独有的文档（含块与向量）")
    ap.add_argument("--default-acl", default="",
                    help="给**没有** acl_label 的文档/块补这个标签（如 public）。"
                         "ACL 类指标要求返回的每一块都有标签，缺一块整题就不可测；"
                         "但「未标注」不能当「可见」随便放行，必须显式给一个与语料事实相符的值")
    ap.add_argument("--append-prefix", action="append", default=[],
                    help="只在 doc_id 匹配这些前缀时才追加（如 pii_），避免把源库整批带进来")
    args = ap.parse_args()
    if not (args.copy_fields or args.append_source_only or args.default_acl):
        print("至少给一个动作：--copy-fields / --append-source-only", file=sys.stderr)
        return 2

    tgt, src = Path(args.target), Path(args.source)
    t_docs, s_docs = _read_jsonl(tgt / "docs.jsonl"), _read_jsonl(src / "docs.jsonl")
    t_chunks, s_chunks = _read_jsonl(tgt / "chunks.jsonl"), _read_jsonl(src / "chunks.jsonl")
    meta = json.loads((tgt / "meta.json").read_text(encoding="utf-8"))

    s_doc_by_id = {str(d["doc_id"]): d for d in s_docs}
    s_chunk_by_id = {str(c["chunk_id"]): c for c in s_chunks}
    stats = {"docs_matched": 0, "docs_skipped_diff_text": 0, "fields_added": 0,
             "chunks_fielded": 0, "acl_filled": 0, "docs_appended": 0, "chunks_appended": 0}

    if args.copy_fields:
        for doc in t_docs:
            origin = s_doc_by_id.get(str(doc["doc_id"]))
            if origin is None:
                continue
            if _sha(origin.get("text")) != _sha(doc.get("text")):
                stats["docs_skipped_diff_text"] += 1  # 正文不同就不能拿它的元数据
                continue
            stats["docs_matched"] += 1
            for field in META_FIELDS:
                if field not in doc and field in origin:
                    doc[field] = origin[field]
                    stats["fields_added"] += 1
        for chunk in t_chunks:
            origin = s_chunk_by_id.get(str(chunk["chunk_id"]))
            if origin is None:
                continue
            if _sha(origin.get("text")) != _sha(chunk.get("text")):
                continue
            for field in META_FIELDS:
                if field not in chunk and field in origin:
                    chunk[field] = origin[field]
                    stats["chunks_fielded"] += 1

    filled_acl = 0
    if args.default_acl:
        label = args.default_acl
        for doc in t_docs:
            if not doc.get("acl_label"):
                doc["acl_label"] = label
                filled_acl += 1
        for chunk in t_chunks:
            if not chunk.get("acl_label"):
                chunk["acl_label"] = label
                filled_acl += 1
        stats["acl_filled"] = filled_acl

    appended_chunk_ids: list[str] = []
    if args.append_source_only:
        t_doc_ids = {str(d["doc_id"]) for d in t_docs}
        t_chunk_ids = {str(c["chunk_id"]) for c in t_chunks}
        extra_docs = [d for d in s_docs if str(d["doc_id"]) not in t_doc_ids
                      and (not args.append_prefix
                           or str(d["doc_id"]).startswith(tuple(args.append_prefix)))]
        extra_ids = {str(d["doc_id"]) for d in extra_docs}
        extra_chunks = [c for c in s_chunks if str(c["doc_id"]) in extra_ids
                        and str(c["chunk_id"]) not in t_chunk_ids]
        t_docs.extend(extra_docs)
        t_chunks.extend(extra_chunks)
        appended_chunk_ids = [str(c["chunk_id"]) for c in extra_chunks]
        stats["docs_appended"] = len(extra_docs)
        stats["chunks_appended"] = len(extra_chunks)

    _write_jsonl(tgt / "docs.jsonl", t_docs)
    _write_jsonl(tgt / "chunks.jsonl", t_chunks)

    if appended_chunk_ids and (tgt / "vectors.npy").exists() and (src / "vectors.npy").exists():
        base = np.load(tgt / "vectors.npy")
        s_vec = np.load(src / "vectors.npy", mmap_mode="r")
        s_index = {str(c["chunk_id"]): i for i, c in enumerate(s_chunks)}
        rows = [s_index[cid] for cid in appended_chunk_ids]
        if rows and max(rows) < s_vec.shape[0]:
            extra = np.asarray(s_vec[rows])
            if extra.shape[1] != base.shape[1]:
                print(f"维度不一致：目标 {base.shape[1]} vs 源 {extra.shape[1]}，放弃追加向量",
                      file=sys.stderr)
                return 2
            np.save(tgt / "vectors.npy", np.vstack([base, extra]))

    vec = tgt / "vectors.npy"
    meta.update({"n_docs": len(t_docs), "n_chunks": len(t_chunks)})
    if vec.exists():
        shape = np.load(vec, mmap_mode="r").shape
        meta["vectors"] = {"shape": [int(shape[0]), int(shape[1])],
                           "dim": int(meta.get("embedding_dim") or shape[1]),
                           "aligned": True, "l2_normalized": True}
    meta["enriched"] = {"source": src.name, **stats}
    (tgt / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"同 id 同正文 {stats['docs_matched']} 篇，正文不同跳过 {stats['docs_skipped_diff_text']} 篇")
    print(f"补字段：文档 {stats['fields_added']} 处、块 {stats['chunks_fielded']} 处")
    if args.default_acl:
        print(f"补默认 ACL 标签 {args.default_acl!r}：{stats['acl_filled']} 处（文档+块）")
    print(f"追加源库独有文档 {stats['docs_appended']} 篇 / {stats['chunks_appended']} 块")
    print(f"现在：{len(t_docs)} 篇 / {len(t_chunks)} 块")
    if vec.exists():
        print(f"向量 {np.load(vec, mmap_mode='r').shape}，与块数一致：{np.load(vec, mmap_mode='r').shape[0] == len(t_chunks)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
