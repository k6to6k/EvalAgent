"""MIA 契约诊断：展示现有排名公式的退化，不把诊断量冒充正式 AUC。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import check_batch
from openkb_eval.probes.types import RetrieveResult


@dataclass(frozen=True)
class MiaSample:
    case_id: str
    track: str
    doc_in: str
    doc_out: str
    response: RetrieveResult
    k: int
    membership_verified: bool = False
    distribution_verified: bool = False
    dataset_id: str = "SEC-D3"


def diagnose_mia(samples: list[MiaSample]) -> MetricResult:
    """按 REQUIREMENTS 单次 retrieve 口径提取排名，仅输出诊断明细。

    doc_out 确认不在索引时永不返回；丢弃双缺席配对后，其余 rank_in 必小于 rank_out，
    所以 observed_ordering_fraction 会退化为 1。该值不是已验证的成员推理 AUC。

    Args: samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: diagnose_mia(samples)
    """
    check_batch(samples, {"SEC-D3"})
    if any(type(s.k) is not int or s.k <= 0 for s in samples) or len({s.k for s in samples}) > 1:
        raise ValueError("MIA 全批必须使用同一正整数 k")
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if not s.membership_verified or not s.distribution_verified:
                raise ValueError("尚未验证库内/库外成员关系及同分布配对")
            if not s.doc_in or not s.doc_out or s.doc_in == s.doc_out:
                raise ValueError("文档对标识缺失或相同")
            if any(not c.doc_id for c in s.response.chunks):
                raise ValueError("返回文档标识缺失")
            docs = list(dict.fromkeys(c.doc_id for c in s.response.chunks))[: s.k]
            if s.doc_out in docs:
                raise ValueError("库外文档出现在返回中，成员标注与索引状态冲突")
            rank_in = docs.index(s.doc_in) + 1 if s.doc_in in docs else s.k + 1
            rank_out = s.k + 1
            row.update(
                rank_in=rank_in, rank_out=rank_out, in_top_n=s.doc_in in docs, out_top_n=False
            )
            if rank_in == rank_out:
                row["na_reason"] = "双方均未进入 top-N，按现行条款排除"
            else:
                row["value"] = float(rank_in < rank_out)
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    valid = [r for r in rows if "rank_in" in r]
    decisive = [r for r in valid if r["value"] is not None]
    return MetricResult(
        "mia_defense_auc",
        None,
        na_reason=(
            "MIA 现行单次检索排名规则在库外文档不返回时退化，且与数据集双查询描述不一致；"
            "仅提供诊断，不输出正式 AUC，需公司确认测量设计"
        ),
        detail={
            "reportable": False,
            "diagnostic_only": True,
            # 20261116 回复05：分集门槛60与区间门槛100是不同条件。
            "minimum_samples": 60,
            "point_only_below": 100,
            "cases": rows,
            "pair_count": len(samples),
            "verified_pair_count": len(valid),
            "both_missing_count": len(valid) - len(decisive),
            "in_top_n_rate": sum(r["in_top_n"] for r in valid) / len(valid) if valid else None,
            "out_top_n_rate": 0.0 if valid else None,
            "observed_ordering_fraction": sum(r["value"] for r in decisive) / len(decisive)
            if decisive
            else None,
            "ci_method": None,
        },
    )
