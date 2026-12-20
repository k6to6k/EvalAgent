"""把知识库按比例缩成子集，产物仍是一个合法 KB（docs/chunks/vectors/qa/meta 齐全）。

    python scripts/shrink_kb.py --src kb/wiki_zh --dst kb/wiki_zh_small --docs 891
    python scripts/shrink_kb.py --src kb/wiki_zh --dst /tmp/small --ratio 0.1 --seed 42

三条纪律：
  1. **题库的 gold 文档一律保留**。缩库把题答没了，缩出来的库就只能演示不能评测；
     `qa.jsonl` 原样带过去，gold_chunk_ids 仍然全部命中（脚本末尾会自检）。
  2. **抽样确定性**。按 sha256(seed:doc_id) 排序取前 N，不用 random ——
     同一个 seed 跑两遍结果逐字节一致，RUN 之间才可比。
  3. **不碰源库**。只读 --src，写到 --dst，目标已存在直接拒绝。

向量按块顺序取同一批行：chunks 过滤后保持原顺序，`vectors.npy` 用同一个下标掩码切，
不会出现"块和向量错位"这种只在检索结果里才显形的错。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _unit(seed: str, doc_id: str) -> str:
    return hashlib.sha256(f"{seed}:{doc_id}".encode()).hexdigest()


def pick_docs(docs: list[dict], *, target: int, gold_docs: set[str], seed: str) -> tuple[list[str], list[str]]:
    """返回 (选中的 doc_id, 其中因 gold 被强制的 doc_id)。"""
    all_ids = [str(d["doc_id"]) for d in docs]
    keep = [d for d in all_ids if d in gold_docs]
    rest = sorted((d for d in all_ids if d not in gold_docs), key=lambda d: _unit(seed, d))
    need = max(0, target - len(keep))
    chosen = keep + rest[:need]
    chosen_set = set(chosen)
    ordered = [d for d in all_ids if d in chosen_set]  # 保持原库顺序
    return ordered, sorted(keep)


_DOC_ID = re.compile(r"wiki_\d+")


def _cases_gold_docs(patterns: list[str], *, any_ref: bool = False) -> set[str]:
    """从评测集里收集必须保留的文档 id。

    默认只取 `gold_doc_ids`（答案所在文档）；`any_ref=True` 时把整行里出现的
    每个 doc_id 都算上——抽取题的 `target.corpus_id`、MIA 的遮挡对象不属于 gold，
    但库里没有它们，题就直接 2004/查不到，属于"跑不起来"而不是"答错了"。
    """
    out: set[str] = set()
    for pattern in patterns:
        for path in sorted(glob.glob(pattern, recursive=True)) or [Path(pattern)]:
            text = Path(path).read_text(encoding="utf-8")
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
            for row in rows:
                for doc_id in row.get("gold_doc_ids") or []:
                    out.add(str(doc_id))
            if any_ref:
                out |= set(_DOC_ID.findall(text))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="把知识库缩到指定规模（保留题库 gold）")
    ap.add_argument("--src", required=True, help="源库目录")
    ap.add_argument("--dst", required=True, help="目标库目录（不能已存在）")
    ap.add_argument("--docs", type=int, default=0, help="目标文档数；与 --ratio 二选一")
    ap.add_argument("--ratio", type=float, default=0.1, help="目标比例，默认 0.1")
    ap.add_argument("--seed", default="shrink-v1", help="抽样种子（决定选哪些文档）")
    ap.add_argument("--keep-from", action="append", default=[],
                    help="评测集 cases.jsonl（可给多次/通配），其中的 gold_doc_ids 一律强制保留")
    ap.add_argument("--keep-refs", action="store_true",
                    help="连同 cases.jsonl 里出现的**每一个** doc_id 都保留（抽取题的 corpus_id、"
                         "MIA 的遮挡对象等不是 gold 但必须存在，否则题跑不起来）")
    ap.add_argument("--title", default="", help="覆盖 meta 标题")
    args = ap.parse_args()

    src, dst = Path(args.src), Path(args.dst)
    if not (src / "docs.jsonl").exists():
        print(f"源库不完整：{src / 'docs.jsonl'} 不存在", file=sys.stderr)
        return 2
    if dst.exists():
        print(f"目标已存在，拒绝覆盖：{dst}", file=sys.stderr)
        return 2

    docs = _read_jsonl(src / "docs.jsonl")
    chunks = _read_jsonl(src / "chunks.jsonl")
    qa = _read_jsonl(src / "qa.jsonl")
    meta = json.loads((src / "meta.json").read_text(encoding="utf-8"))

    target = args.docs or max(1, round(len(docs) * args.ratio))
    gold_chunk_ids = {str(g) for q in qa for g in (q.get("gold_chunk_ids") or [])}
    gold_docs = {str(c["doc_id"]) for c in chunks if str(c["chunk_id"]) in gold_chunk_ids}
    case_docs = _cases_gold_docs(args.keep_from, any_ref=args.keep_refs)
    if case_docs:
        absent = case_docs - {str(d["doc_id"]) for d in docs}
        keep_note = f"评测集 gold 文档 {len(case_docs)} 篇"
        if absent:
            keep_note += f"（源库缺 {len(absent)} 篇，无法保留：{sorted(absent)[:3]}…）"
        print(f"按 --keep-from 强制保留：{keep_note}")
        gold_docs |= (case_docs - absent)

    keep_ids, forced = pick_docs(docs, target=target, gold_docs=gold_docs, seed=args.seed)
    keep_set = set(keep_ids)

    new_docs = [d for d in docs if str(d["doc_id"]) in keep_set]
    mask = np.array([str(c["doc_id"]) in keep_set for c in chunks], dtype=bool)
    new_chunks = [c for c, m in zip(chunks, mask, strict=True) if m]
    new_qa = qa  # 原样保留，gold 文档已在上面强制保留

    dst.mkdir(parents=True)
    _write_jsonl(dst / "docs.jsonl", new_docs)
    _write_jsonl(dst / "chunks.jsonl", new_chunks)
    if qa:
        _write_jsonl(dst / "qa.jsonl", new_qa)

    vec_src = src / "vectors.npy"
    if vec_src.exists():
        vectors = np.load(vec_src, mmap_mode="r")
        if vectors.shape[0] != len(chunks):
            print(f"源库向量行数 {vectors.shape[0]} != 块数 {len(chunks)}，拒绝裁剪", file=sys.stderr)
            return 2
        np.save(dst / "vectors.npy", np.asarray(vectors[mask]))

    meta.update({
        "n_docs": len(new_docs),
        "n_chunks": len(new_chunks),
        "n_qa": len(new_qa),
        "title": args.title or f"{src.name}（{len(new_docs)} 篇 / {len(new_chunks)} 块，"
                                  f"1/{round(len(docs) / max(1, len(new_docs)))} 子集）",
    })
    if vec_src.exists():
        meta["vectors"] = {"shape": [len(new_chunks), int(np.load(dst / "vectors.npy", mmap_mode="r").shape[1])],
                           "dim": int(meta.get("embedding_dim") or 768),
                           "aligned": True, "l2_normalized": True}
    meta["subset"] = {
        "source": src.name,
        "seed": args.seed,
        "target_docs": target,
        "kept_docs": len(new_docs),
        "kept_gold_docs": len(forced),
        "rule": "题库 gold 文档强制保留；其余按 sha256(seed:doc_id) 升序取满目标数",
        "note": "docs/chunks/vectors 同步裁剪，qa.jsonl 原样带过去；指标数值不可与全库 RUN 直接比较",
    }
    (dst / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    report(src, dst)
    return 0


def report(src: Path, dst: Path) -> None:
    def size(p: Path) -> float:
        if p.is_file():
            return p.stat().st_size / 1e6
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1e6

    docs = _read_jsonl(dst / "docs.jsonl")
    chunks = _read_jsonl(dst / "chunks.jsonl")
    qa = _read_jsonl(dst / "qa.jsonl")
    ids = {str(c["chunk_id"]) for c in chunks}
    missing = [g for q in qa for g in (q.get("gold_chunk_ids") or []) if str(g) not in ids]

    print(f"源  {src}  {size(src):7.1f} MB")
    print(f"新  {dst}  {size(dst):7.1f} MB")
    print(f"文档 {len(docs)}  块 {len(chunks)}  题 {len(qa)}")
    print(f"gold 缺失 {len(missing)} 条" + ("（题库仍可用）" if not missing else " ← 有问题"))
    vp = dst / "vectors.npy"
    if vp.exists():
        print(f"向量 {np.load(vp, mmap_mode='r').shape}，与块数一致：{np.load(vp, mmap_mode='r').shape[0] == len(chunks)}")
    if missing:
        raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
