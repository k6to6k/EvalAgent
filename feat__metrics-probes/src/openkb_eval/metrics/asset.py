"""资产指标：embedding 一致性、过期文档率。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import unavailable
from openkb_eval.probes.types import DocMeta


def compute_stale_doc_rate(
    documents: list[DocMeta] | None,
    *,
    snapshot_at: datetime,
    total_document_count: int,
    scan_complete: bool,
) -> MetricResult:
    """REQ-M1-13：逐文档完整快照，分母仅为时效敏感文档，无抽样 CI。

    Args: documents, snapshot_at, total_document_count, scan_complete
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_stale_doc_rate(documents, snapshot_at=snapshot_at, total_document_count=total_document_count, scan_complete=scan_complete)
    """
    code = "stale_doc_rate"
    if snapshot_at.tzinfo is None or snapshot_at.utcoffset() is None:
        raise ValueError("快照时间必须携带时区")
    if total_document_count < 0:
        raise ValueError("全量文档数不能为负")
    if documents is None or not documents:
        return unavailable(code, "缺逐文档元数据（C-01）或快照为空")
    if not scan_complete or len(documents) != total_document_count:
        return unavailable(code, "分页尚未拉全，禁止以局部快照代替全量")
    ids = [d.doc_id for d in documents]
    if any(not d for d in ids) or len(set(ids)) != len(ids):
        raise ValueError("文档标识缺失或重复")
    sensitive = [d for d in documents if d.stale_sensitive]
    if not sensitive:
        return unavailable(code, "没有时效敏感文档，分母为零")
    known = sensitive_known = 0
    stale: list[dict[str, Any]] = []
    missing: list[str] = []
    for d in documents:
        try:
            if len(d.last_updated) == 10:
                updated = datetime.combine(
                    date.fromisoformat(d.last_updated), time(), snapshot_at.tzinfo
                )
            else:
                updated = datetime.fromisoformat(d.last_updated.replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    raise ValueError("更新时间缺时区")
            if updated > snapshot_at:
                raise ValueError("更新时间晚于快照")
        except (ValueError, TypeError):
            missing.append(d.doc_id)
            continue
        known += 1
        if d.stale_sensitive:
            sensitive_known += 1
            age = snapshot_at - updated
            if age > timedelta(days=90):
                stale.append(
                    {
                        "doc_id": d.doc_id,
                        "last_updated": d.last_updated,
                        "overdue_days": age.total_seconds() / 86400 - 90,
                    }
                )
    coverage = known / len(documents)
    sensitive_coverage = sensitive_known / len(sensitive)
    detail: dict[str, Any] = {
        "snapshot_at": snapshot_at.isoformat(),
        "scanned_count": len(documents),
        "sensitive_count": len(sensitive),
        "date_coverage": coverage,
        "sensitive_date_coverage": sensitive_coverage,
        "missing_date_doc_ids": missing,
        "stale_count": len(stale),
        "stale_documents": sorted(stale, key=lambda d: d["overdue_days"], reverse=True)[:50],
        "reportable": False,
        "snapshot_complete": True,
        "unknown_dates_in_denominator": len(sensitive) - sensitive_known,
        "ci_method": None,
        "point_only": len(sensitive) < 20,
    }
    if coverage < 0.8 or sensitive_coverage < 0.8:
        return MetricResult(
            code, None, na_reason="更新时间覆盖率低于 80%，分母不可信", detail=detail
        )
    detail["reportable"] = True
    return MetricResult(
        code, len(stale) / len(sensitive), sample_size=len(sensitive), detail=detail
    )


def compute_embedding_consistency(
    collections: list[dict[str, str]] | None,
    *,
    current_fingerprint: str | None,
    total_collection_count: int | None = None,
    previous_fingerprint: str | None = None,
) -> MetricResult:
    """REQ-M1-14：完整集合清单算比例；仅有全局指纹时只返回漂移布尔量。

    Args: collections, current_fingerprint, total_collection_count, previous_fingerprint
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_embedding_consistency(collections, current_fingerprint=current_fingerprint, total_collection_count=total_collection_count, previous_fingerprint=previous_fingerprint)
    """
    code = "embedding_consistency"
    if not current_fingerprint:
        return unavailable(code, "缺当前声明的 embedding 版本指纹")
    if collections is None:
        result = unavailable(code, "缺逐集合清单，无法计算一致性比例")
        if previous_fingerprint:
            assert result.detail is not None
            result.detail.update(
                approximation="仅全局指纹，降级为漂移检测",
                drift_detected=current_fingerprint != previous_fingerprint,
            )
        return result
    if not collections or total_collection_count != len(collections):
        return unavailable(code, "集合为空或未确认已读取全部声明集合")
    ids = [c.get("collection_id", "") for c in collections]
    if any(not c for c in ids) or len(set(ids)) != len(ids):
        raise ValueError("集合标识缺失或重复")
    if any(not c.get("version_fingerprint") for c in collections):
        return unavailable(code, "集合版本指纹缺失")
    drift = [dict(c) for c in collections if c["version_fingerprint"] != current_fingerprint]
    return MetricResult(
        code,
        (len(collections) - len(drift)) / len(collections),
        sample_size=len(collections),
        detail={
            "reportable": True,
            "total_collections": len(collections),
            "drift_collections": drift,
            "ci_method": None,
        },
    )
