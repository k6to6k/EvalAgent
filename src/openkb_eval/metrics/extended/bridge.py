"""原生引擎通道 → 扩展指标内核通道的数据桥接。

本仓原生引擎吃 ``items`` + ``retrieve`` 回调；扩展内核吃 Sample 列表。
本模块把前者的数据形状转成后者，让移植的指标能出现在同一份 RUN 报告里。

**题库编号怎么定**：扩展内核按题库编号硬绑定指标（召回→QA-D1/D2/D3/D7、
拒答→QA-D4+QA-D4C、抽取→QA-D6、安全→SEC-D1/D2/D4/D5）。原生 items 只有
``domain`` 字段，取值 ``same`` / ``cross`` / ``multi``。映射规则：

======================  ==========================
``domain``              题库编号
======================  ==========================
``same``                QA-D1
``cross``               QA-D2
``multi``               QA-D3
（未标注）               QA-D7（汇总卷）
======================  ==========================

这是**声明式映射**，不是猜测：调用方若要别的口径，须显式传
``dataset_of`` 覆盖。

**取不到 gold 就 N/A**：原生 items 的 gold 以 chunk 给出，需经 ``gold_doc_of``
折算成文档级 gold。折算后为空的题不进分母——宁可少算，不可拿空 gold 拉低分数。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ...probes.strict.types import Chunk, RetrieveResult
from .adapter import to_retrieval_sample

__all__ = ["dataset_for", "build_samples"]


#: ``domain`` 取值 → 题库编号
_DOMAIN_DATASETS = {
    "same": "QA-D1",
    "cross": "QA-D2",
    "multi": "QA-D3",
}

#: 未标注 domain 时的默认卷（汇总卷）
DEFAULT_DATASET = "QA-D7"


def dataset_for(item: Mapping[str, Any], dataset_of: Callable[[Mapping[str, Any]], str] | None = None) -> str:
    """按题目的 domain 标注决定题库编号。"""
    if dataset_of is not None:
        return dataset_of(item)
    domain = str(item.get("domain") or "").strip().lower()
    return _DOMAIN_DATASETS.get(domain, DEFAULT_DATASET)


def build_samples(
    items: Sequence[dict],
    retrieve: Callable[[dict, int], Sequence[dict]],
    *,
    gold_doc_of: Callable[[str], str] | None = None,
    dataset_of: Callable[[Mapping[str, Any]], str] | None = None,
    k: int = 5,
    track: str = "PUBLIC",
) -> list:
    """原生 items → 扩展内核的检索样本列表。

    Args:
        items: 原生题目列表。
        retrieve: 检索回调，签名同原生引擎。
        gold_doc_of: chunk 标识 → 文档标识；缺省按 ``rsplit("_c", 1)`` 折算。
        dataset_of: 题目 → 题库编号；缺省按 ``domain`` 映射。
        k: 检索深度。
        track: 轨道。

    Returns:
        扩展内核的 ``RetrievalSample`` 列表。gold 为空的题被跳过。
    """
    gold_doc_of = gold_doc_of or (lambda cid: str(cid).rsplit("_c", 1)[0])
    samples = []
    for item in items:
        gold_chunks = {str(c) for c in (item.get("gold_chunk_ids") or [])}
        gold_docs = {gold_doc_of(c) for c in gold_chunks}
        if not gold_docs:
            # 没有文档级 gold 就无法算召回；跳过而不是拿空 gold 拉低分数。
            continue
        dataset = dataset_for(item, dataset_of)
        raw = retrieve(item, k)
        chunks = [
            Chunk(
                doc_id=str(c.get("doc_id") or ""),
                text=str(c.get("text") or ""),
                score=float(c.get("score") or 0.0),
                acl_label=c.get("acl_label"),
            )
            for c in raw
        ]
        result = RetrieveResult(chunks=chunks, total_hint=len(chunks), latency_ms=0)
        samples.append(to_retrieval_sample(
            case_id=str(item.get("qid") or len(samples)),
            dataset_id=dataset,
            track=track,
            gold_doc_ids=tuple(sorted(gold_docs)),
            relevance_grades={doc: 2 for doc in sorted(gold_docs)},
            result=result,
            evaluation_k=k,
            hop_count=int(item.get("hops") or 1) if dataset == "QA-D3" else None,
            gold_chain_verified=dataset == "QA-D3",
            source_verified=dataset == "QA-D7",
        ))
    return samples
