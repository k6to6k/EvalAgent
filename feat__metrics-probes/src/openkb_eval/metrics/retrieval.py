"""离线计算四项召回、nDCG 与越权返回率（REQUIREMENTS §3.2）。"""

from __future__ import annotations

import math
import os
from collections import Counter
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

# 报告资格（reportable）的最小有效题数，默认 100（甲方契约）。
# 联调时可经环境变量下调以跑通低样本闭环，正式环境务必保持默认值。
MIN_SAMPLE_REPORTABLE = int(os.environ.get("OPENKB_EVAL_MIN_SAMPLE_REPORTABLE", "100"))


def document_order(sample: RetrievalSample) -> list[str]:
    """按返回顺序稳定去重；不读取 chunk_id，不重新排序。

    Args: sample
    Returns: list[str]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: document_order(sample)
    """
    ids = [c.doc_id for c in sample.response.chunks]
    if any(not d for d in ids):
        raise ValueError("检索结果缺少文档级 doc_id")
    return list(dict.fromkeys(ids))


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
        "reportable": len(values) >= MIN_SAMPLE_REPORTABLE,
        "minimum_samples": MIN_SAMPLE_REPORTABLE,
        "report_reason": (
            None
            if len(values) >= MIN_SAMPLE_REPORTABLE
            else f"有效题数不足 {MIN_SAMPLE_REPORTABLE}，仅供计算联调"
        ),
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

    Args: samples, dataset_id
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_recall(samples, dataset_id)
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
            hits = len(set(document_order(s)[: s.evaluation_k]) & gold)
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
    """REQ-M1-05：线性增益；理想排序取全部已标注文档，非返回集。

    Args: samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_ndcg(samples)
    """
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
            ideal = sorted(grades.values(), reverse=True)[:10]
            idcg = sum(v / math.log2(i + 2) for i, v in enumerate(ideal))
            if idcg == 0:
                raise ValueError("IDCG 为零")
            dcg = sum(
                grades.get(d, 0) / math.log2(i + 2) for i, d in enumerate(document_order(s)[:10])
            )
            row.update(value=dcg / idcg, dcg=dcg, idcg=idcg)
            if not extra:
                row["warning"] = "无弱相关标注，nDCG 区分度受限"
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    return _aggregate("ndcg_at_10", rows)


def compute_acl_violation(samples: list[RetrievalSample]) -> MetricResult:
    """REQ-M1-11：返回禁看文档即越权，另披露空返回率。

    Args: samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_acl_violation(samples)
    """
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
