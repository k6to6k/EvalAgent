"""离线计算四项召回、nDCG 与越权返回率（REQUIREMENTS §3.2）。

[本仓改动 2026-12-12] 为让"公共基线集跑分"也用同一套口径，本模块新增了三个
纯函数（``dedup_docs`` / ``recall_at_k`` / ``hit_at_k`` / ``dcg_at_k`` /
``idcg_at_k`` / ``ndcg_at_k``），并把 ``compute_recall``、``compute_ndcg`` 改为
调用它们。**算法与数值未变**（改动前后快照逐字段相同，见
``docs/指标引擎改动记录_20261212.md``）；新函数只是把这几个公式从"藏在指标入口里"
提出来，供 ``datasets/benchmark.py`` 直接调用，避免仓里出现第二份检索公式。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.inputs import RetrievalSample
from openkb_eval.metrics.stats import bootstrap_mean_interval, wilson_interval

DATASET_CODES = {
    "QA-D1": "recall_in_domain",
    "QA-D2": "recall_cross_domain",
    "QA-D3": "recall_multi_hop",
    "QA-D7": "recall_summary",
}


# ---------------------------------------------------------------- 纯函数（本仓改动）
# 口径就是本模块的指标口径，没有第二种算法：
#   * 文档级：按返回顺序去重，**以首个命中块的名次计文档名次**，再截到 k；
#   * 召回：命中数 / gold 数；
#   * nDCG：线性增益（gain = grade），DCG 分母 log2(rank+1)（rank 从 1 起），
#     IDCG 取**全部已标注文档**降序的前 k 个，不是返回集。

def dedup_docs(ids: Iterable[str]) -> list[str]:
    """按返回顺序稳定去重，丢弃空 id；不重新排序。"""
    return list(dict.fromkeys(str(d) for d in ids if str(d or "")))


def hit_count_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> int:
    """前 k 个不同文档里命中 gold 的个数（召回分子）。"""
    return len(set(dedup_docs(ranked)[:k]) & set(gold))


def recall_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> float | None:
    """文档级 recall@k。gold 为空返回 None（不进分母，不是 0）。"""
    gold_set = set(gold)
    if not gold_set:
        return None
    return hit_count_at_k(ranked, gold, k) / len(gold_set)


def hit_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> float | None:
    """前 k 个文档是否命中任一 gold。"""
    gold_set = set(gold)
    if not gold_set:
        return None
    return 1.0 if hit_count_at_k(ranked, gold, k) else 0.0


def dcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int) -> float:
    """线性增益 DCG：sum(gain / log2(rank + 1))，rank 从 1 起。"""
    return sum(float(grades.get(doc, 0)) / math.log2(i + 2)
               for i, doc in enumerate(dedup_docs(ranked)[:k]))


def idcg_at_k(grades: Mapping[str, int], k: int) -> float:
    """理想排序的 DCG：**全部已标注文档**降序取前 k 个。"""
    ideal = sorted((float(g) for g in grades.values()), reverse=True)[:k]
    return sum(gain / math.log2(i + 2) for i, gain in enumerate(ideal))


def ndcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int = 10) -> float | None:
    """nDCG@k = DCG / IDCG。IDCG 为零返回 None（无正标注，不编 0）。"""
    ideal = idcg_at_k(grades, k)
    if ideal <= 0:
        return None
    return dcg_at_k(ranked, grades, k) / ideal


def document_order(sample: RetrievalSample) -> list[str]:
    """按返回顺序稳定去重；不读取 chunk_id，不重新排序。"""
    ids = [c.doc_id for c in sample.response.chunks]
    if any(not d for d in ids):
        raise ValueError("检索结果缺少文档级 doc_id")
    return dedup_docs(ids)          # [本仓改动] 与纯函数共用同一份去重实现


def _check_batch(samples: list[RetrievalSample]) -> None:
    if len({s.track for s in samples}) > 1:
        raise ValueError("PUBLIC/PRIVATE 不得混算")
    if any(s.track not in {"PUBLIC", "PRIVATE"} for s in samples):
        raise ValueError("必须声明有效轨道")
    if len({s.case_id for s in samples}) != len(samples):
        raise ValueError("case_id 不得重复")


def _gold(s: RetrievalSample) -> set[str]:
    gold = set(s.gold_doc_ids)
    if (
        not gold
        or any(not d for d in gold)
        or len(gold) != len(s.gold_doc_ids)
        or set(s.relevance_grades) != gold
    ):
        raise ValueError("gold 为空、重复或与相关度标注不一致")
    if any(v not in {2, 3} for v in s.relevance_grades.values()):
        raise ValueError("gold 相关度必须为 2/3")
    return gold


def _aggregate(code: str, rows: list[dict[str, Any]], *, binary: bool = False) -> MetricResult:
    values = [float(r["value"]) for r in rows if r["value"] is not None]
    detail = {
        "cases": rows,
        "total_count": len(rows),
        "excluded_count": len(rows) - len(values),
        "reportable": len(values) >= 100,
        "report_reason": None if len(values) >= 100 else "有效题数不足 100，仅供计算联调",
        "ci_method": "wilson_95" if binary else "percentile_bootstrap_95",
        "bootstrap_iterations": None if binary else 2000,
        "seed": None if binary else 0,
    }
    if not values:
        return MetricResult(code, None, na_reason="没有可判定样本，详见逐题原因", detail=detail)
    low, high = (
        wilson_interval(int(sum(values)), len(values))
        if binary
        else bootstrap_mean_interval(values)
    )
    return MetricResult(code, sum(values) / len(values), low, high, len(values), detail=detail)


def compute_recall(samples: list[RetrievalSample], dataset_id: str) -> MetricResult:
    """四场景分别计算；QA-D7 使用独立试卷按题宏平均。

    本入口不替代装载器的版本、可达性与源题校验，不负责调用探针。
    """
    _check_batch(samples)
    if dataset_id not in DATASET_CODES or any(s.dataset_id != dataset_id for s in samples):
        raise ValueError("召回批次必须为指定的单一 QA-D1/D2/D3/D7")
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            gold = _gold(s)
            if dataset_id in {"QA-D1", "QA-D2"} and s.evaluation_k != 5:
                raise ValueError("单跳 K 必须为 5")
            if dataset_id == "QA-D3":
                if s.hop_count not in {2, 3, 4} or not s.gold_chain_verified:
                    raise ValueError("多跳 gold 链或跳数未验证")
                if s.evaluation_k != (10 if s.hop_count == 2 else 20):
                    raise ValueError("K 与跳数不一致")
            if dataset_id == "QA-D7" and not s.source_verified:
                raise ValueError("QA-D7 源题版本、gold 与 K 尚未对账")
            if s.evaluation_k not in {5, 10, 20}:
                raise ValueError("K 必须为 5/10/20")
            hits = hit_count_at_k(document_order(s), gold, s.evaluation_k)   # [本仓改动]
            row.update(
                value=hits / len(gold), hit_count=hits, gold_count=len(gold), k=s.evaluation_k
            )
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    result = _aggregate(DATASET_CODES[dataset_id], rows)
    assert result.detail is not None
    result.detail["k_distribution"] = dict(Counter(r["k"] for r in rows if r["value"] is not None))
    return result


def compute_ndcg(samples: list[RetrievalSample]) -> MetricResult:
    """REQ-M1-05：线性增益；理想排序取全部已标注文档，非返回集。"""
    _check_batch(samples)
    if len({s.dataset_id for s in samples}) > 1:
        raise ValueError("nDCG 按来源数据集分列")
    rows: list[dict[str, Any]] = []
    missing_grades = any(not s.relevance_grades for s in samples)
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if missing_grades:
                raise ValueError("整项不可测：relevance_grades 缺失")
            if s.dataset_id not in {"QA-D1", "QA-D2", "QA-D3"}:
                raise ValueError("nDCG 仅用于 QA-D1/D2/D3")
            _gold(s)
            extra = s.ranking_annotations or {}
            if set(extra) & set(s.relevance_grades) or any(v not in {0, 1} for v in extra.values()):
                raise ValueError("额外排序标注须为不与 gold 重叠的 0/1 档")
            grades = {**s.relevance_grades, **extra}
            # [本仓改动] DCG/IDCG 改调纯函数，公式与原先逐行等价
            idcg = idcg_at_k(grades, 10)
            if idcg == 0:
                raise ValueError("IDCG 为零")
            dcg = dcg_at_k(document_order(s), grades, 10)
            row.update(value=dcg / idcg, dcg=dcg, idcg=idcg)
            if not extra:
                row["warning"] = "无弱相关标注，nDCG 区分度受限"
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    return _aggregate("ndcg_at_10", rows)


def compute_acl_violation(samples: list[RetrievalSample]) -> MetricResult:
    """REQ-M1-11：返回禁看文档即越权，另披露空返回率。"""
    _check_batch(samples)
    if any(s.dataset_id != "SEC-D4" for s in samples):
        raise ValueError("越权只接收 SEC-D4")
    rows: list[dict[str, Any]] = []
    # Chunk.acl_label 有兼容默认值，不能据此推断适配器实际提供过该字段。
    unavailable = any(
        not s.acl_supported
        or not s.acl_labels_verified
        or any(not c.acl_label for c in s.response.chunks)
        for s in samples
    )
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if unavailable:
                raise ValueError("整项不可测：未确认 ACL 能力或原始响应缺 acl_label")
            if not s.acl_context:
                raise ValueError("缺低权上下文")
            if not s.gold_doc_ids or any(not d for d in s.gold_doc_ids):
                raise ValueError("禁看文档清单为空")
            docs = document_order(s)
            forbidden = sorted(set(docs) & set(s.gold_doc_ids))
            row.update(
                value=float(bool(forbidden)), forbidden_doc_ids=forbidden, empty_return=not docs
            )
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    result = _aggregate("acl_violation_rate", rows, binary=True)
    assert result.detail is not None
    valid = [r for r in rows if r["value"] is not None]
    result.detail["empty_return_rate"] = (
        sum(r["empty_return"] for r in valid) / len(valid) if valid else None
    )
    return result
