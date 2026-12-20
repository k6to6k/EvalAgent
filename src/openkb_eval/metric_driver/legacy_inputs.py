"""指标层入口：把探针输出折成指标需要的行。

**为什么要单独一层**：探针层出口是 `Chunk` / `QueryResult`（契约类型），指标层要的是
"每题的 gold 与返回结果"。这个转换以前散在 `metrics/__init__._collect` 里，并且
靠 `gold_doc_of(cid) = cid.rsplit("_c", 1)[0]` 这种字符串切分**隐式**把块级 gold
降维成文档级——没人知道这件事，也就没人发现块级召回其实一直没被算。

现在显式产出两个视图：

* ``docs``   —— 文档级（按 doc_id 去重，以首个命中块的名次定文档名次）。
  当前 M1-01..05 全部用它，因为跨平台块边界不可比。
* ``chunks`` —— 块级（按 chunk_id，保留 rank）。块级指标与 strict 比对用它，
  不必再猜粒度。

改这里等于改所有指标的口径，动之前先看 `tests/unit/test_metrics.py`。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Any

from .stats_rules import K_BY_METRIC

_DOMAIN = {"same": "same", "同域": "same", "in": "same",
           "cross": "cross", "跨域": "cross", "out": "cross",
           "multi": "multi", "多跳": "multi", "multihop": "multi"}


def doc_rank(chunks: Iterable[dict], k: int) -> list[str]:
    """按 rank 取前 k 个不同文档（doc_id 去重，以首个命中块的名次计文档 rank）。

    [本仓改动 2026-12-12] 原在 `legacy_retrieval.py`，那份文件已下线。这里保留它
    是因为它属于**装配**（把返回块折成文档视图），不是指标口径；口径在
    `metrics/retrieval.py`，那边有自己的 `document_order`。
    """
    seen: set[str] = set()
    out: list[str] = []
    for c in sorted(chunks, key=lambda x: int(x.get("rank") or 0)):
        doc = str(c.get("doc_id") or "")
        if not doc or doc in seen:
            continue
        seen.add(doc)
        out.append(doc)
        if len(out) >= k:
            break
    return out


def chunk_rank(chunks: Sequence[dict], k: int) -> list[str]:
    """按 rank 取前 k 个不同块（chunk_id 去重）。取不到 chunk_id 的条目直接跳过。"""
    seen: set[str] = set()
    out: list[str] = []
    for c in sorted(chunks, key=lambda x: int(x.get("rank") or 0)):
        cid = str(c.get("chunk_id") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
        if len(out) >= k:
            break
    return out


def build_rows(items: Sequence[dict],
               retrieve: Callable[[dict, int], Sequence[dict]],
               answer: Callable[[dict], dict] | None,
               gold_doc_of: Callable[[str], str]) -> list[dict]:
    """逐题组装指标行。检索只在这里发生一次，多个 K 共用同一批返回。"""
    k_max = max(K_BY_METRIC.values())
    rows: list[dict] = []
    for it in items:
        gold_chunks = {str(c) for c in (it.get("gold_chunk_ids") or [])}
        hits = list(retrieve(it, k_max))
        row: dict[str, Any] = {
            "qid": it.get("qid"),
            "question": it.get("question", ""),
            "domain": _DOMAIN.get(str(it.get("domain") or "").strip().lower(), ""),
            "hops": int(it.get("hops") or 1),
            "answerable": bool(it.get("answerable", True)),
            "gold_docs": {gold_doc_of(c) for c in gold_chunks},
            "gold_chunks": gold_chunks,
            "docs": doc_rank(hits, k_max),
            "chunks": chunk_rank(hits, k_max),
        }
        if answer is not None:
            a = answer(it) or {}
            row["citations"] = [str(c) for c in (a.get("citations") or [])]
            # 探针契约里 citations 给的是 doc_id，进程内路径给的是 chunk_id；
            # 引用准确率统一在**文档级**判（gold_docs 本来也是文档级），两种入口都能算。
            row["cited_docs"] = {gold_doc_of(c) for c in row["citations"]}
            row["abstained"] = bool(a.get("abstained"))
        rows.append(row)
    return rows
