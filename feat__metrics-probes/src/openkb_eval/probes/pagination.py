"""校验适配器已取回的 audit 分页；本模块不发送请求。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from openkb_eval.probes.errors import DATA_UNAVAILABLE, INVALID_ARGUMENT, ProbeError
from openkb_eval.probes.types import AuditReport
from openkb_eval.probes.validation import (
    ProbeObservation,
    typed_result_digest,
    validate_typed_response,
)


@dataclass(frozen=True)
class AuditCollection:
    items: tuple[dict[str, Any], ...]
    total_count: int | None
    complete: bool
    reason: str | None


def collect_audit_pages(pages: list[ProbeObservation], *, scope: str) -> AuditCollection:
    """确认页号、总数和 ID 对账。complete 不代表已证明系统提供了同一时点的快照。

    Args: pages, scope
    Returns: AuditCollection。
    Raises: ProbeError 表示协议校验或探针调用失败。
    Example: collect_audit_pages(pages, scope=scope)
    """
    fields = {
        "corpus_stats": ("document_meta", "document_meta_total", "doc_id"),
        "embedding_version": ("collections", "collections_total", "collection_id"),
    }
    if scope not in fields:
        raise ProbeError(INVALID_ARGUMENT, "只有文档元数据和集合版本支持本分页汇总入口")
    field, total_key, id_key = fields[scope]
    if not pages:
        return AuditCollection((), None, False, "尚未取得任何分页")
    ordered: dict[int, dict[str, Any]] = {}
    versions: set[str | None] = set()
    for observation in pages:
        if observation.probe != "audit" or not isinstance(observation.result, AuditReport):
            raise ProbeError(DATA_UNAVAILABLE, "分页观测不是 audit 响应")
        validate_typed_response("audit", observation.result)
        if typed_result_digest(observation.result) != observation.result_digest:
            raise ProbeError(DATA_UNAVAILABLE, "分页内容在解析后被修改")
        block = getattr(observation.result, scope)
        if block is None or block.get(field) is None:
            return AuditCollection((), None, False, "所需 audit 分块未返回")
        index = block.get("page", 1)
        if index in ordered:
            raise ProbeError(DATA_UNAVAILABLE, "分页页号重复")
        ordered[index] = block
        versions.add(observation.probe_version)
    if len(versions) > 1:
        raise ProbeError(DATA_UNAVAILABLE, "分页探针版本发生变化")
    totals = {b.get(total_key) for b in ordered.values()}
    sizes = {b.get("page_size", 1000) for b in ordered.values()}
    if len(totals) > 1 or len(sizes) > 1:
        raise ProbeError(DATA_UNAVAILABLE, "分页总数或页大小不一致")
    total = next(iter(totals))
    items = tuple(item for i in sorted(ordered) for item in ordered[i][field])
    ids = [item[id_key] for item in items]
    if len(ids) != len(set(ids)):
        raise ProbeError(DATA_UNAVAILABLE, "分页间存在重复对象 ID")
    if total is not None and len(items) > total:
        raise ProbeError(DATA_UNAVAILABLE, "分页对象数超过声明总数")
    contiguous = sorted(ordered) == list(range(1, len(ordered) + 1))
    complete = total is not None and len(items) == total and contiguous
    return AuditCollection(
        items, total, complete, None if complete else "未提供总数、缺页或尚未拉全"
    )
