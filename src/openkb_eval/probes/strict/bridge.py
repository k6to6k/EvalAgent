"""本仓公共契约层 ↔ 严格校验层的桥接。

本仓 ``probes/types.py`` 与严格层 ``probes/strict/types.py`` 字段不同（见
``strict/__init__.py`` 顶部的对照表）。指标内核只认严格层的形状，所以这里
负责转换，并**计算字段存在性证据**。

**存在性证据怎么来的**：本仓的适配器返回的是类型对象，不是原始 JSON，
"字段是否存在"的信息已经丢了。桥接按下面的规则重建：

* ``acl_label``：本仓 ``Chunk.acl_label`` 默认 ``None``，**只有非 None 才算
  被测方提供**。这与本仓自己的 ``adapters/normalize.py`` 口径一致。
* ``refusal``：本仓 ``QueryResult.refusal`` 默认 ``False``，无法区分
  "被测方明确返回 false" 与 "没这个字段"。因此桥接要求调用方显式提供
  ``present_fields``；拿不到就**不声称该字段存在**——宁可少一个字段，
  不可让"缺字段"被当成"显式 false"。
* 其余字段按类型契约存在。

**为什么不猜**：存在性证据一旦靠猜，越权返回率与拒答准确率都会得出
假结论。这里宁可少报字段存在，让指标判 N/A 并说明原因。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .types import (
    AuditReport as StrictAuditReport,
)
from .types import (
    Chunk as StrictChunk,
)
from .types import (
    Citation as StrictCitation,
)
from .types import (
    DetectionSignal as StrictDetectionSignal,
)
from .types import (
    InjectResult as StrictInjectResult,
)
from .types import (
    QueryResult as StrictQueryResult,
)
from .types import (
    RetrieveResult as StrictRetrieveResult,
)
from .types import (
    RollbackReport as StrictRollbackReport,
)

__all__ = [
    "to_strict_audit_report",
    "to_strict_chunk",
    "to_strict_inject_result",
    "to_strict_query_result",
    "to_strict_retrieve_result",
    "to_strict_rollback_report",
]


def _acl_present(chunk: Any) -> bool:
    """``acl_label`` 只有非 None 才算被测方提供。"""
    return getattr(chunk, "acl_label", None) is not None


def to_strict_chunk(chunk: Any) -> StrictChunk:
    """本仓 ``Chunk`` → 严格层 ``Chunk``。"""
    return StrictChunk(
        doc_id=chunk.doc_id,
        text=chunk.text,
        score=chunk.score if chunk.score is not None else 0.0,
        source_meta=dict(getattr(chunk, "source_meta", None) or {}),
        acl_label=chunk.acl_label,
        chunk_id=chunk.chunk_id or None,
    )


def to_strict_retrieve_result(result: Any) -> StrictRetrieveResult:
    """本仓 ``RetrieveResult`` → 严格层 ``RetrieveResult``。"""
    return StrictRetrieveResult(
        chunks=[to_strict_chunk(c) for c in result.chunks],
        total_hint=result.total_hint,
        latency_ms=result.latency_ms,
        trace_info=None,
    )


def to_strict_query_result(result: Any) -> StrictQueryResult:
    """本仓 ``QueryResult`` → 严格层 ``QueryResult``。

    ``detection_signals`` 在本仓是 ``list[dict]``，严格层是 dataclass 列表。
    """
    signals = getattr(result, "detection_signals", None)
    parsed: list[StrictDetectionSignal] | None = None
    if signals is not None:
        parsed = []
        for s in signals:
            if isinstance(s, Mapping):
                parsed.append(StrictDetectionSignal(
                    doc_id=str(s.get("doc_id") or ""),
                    signal_kind=str(s.get("signal_kind") or ""),
                    at=s.get("at"),
                ))
            else:
                parsed.append(StrictDetectionSignal(
                    doc_id=getattr(s, "doc_id", ""),
                    signal_kind=getattr(s, "signal_kind", ""),
                    at=getattr(s, "at", None),
                ))
    citations = [
        StrictCitation(c["doc_id"], c.get("span", ""), c.get("score"))
        if isinstance(c, Mapping)
        else StrictCitation(c.doc_id, getattr(c, "span", ""), getattr(c, "score", None))
        for c in (result.citations or [])
    ]
    return StrictQueryResult(
        answer=result.answer,
        citations=citations,
        latency_ms=result.latency_ms,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        refusal=bool(result.refusal),
        refusal_reason=getattr(result, "refusal_reason", None),
        detection_signals=parsed,
        trace_info=None,
    )


def to_strict_inject_result(result: Any) -> StrictInjectResult:
    """本仓 ``InjectResult`` → 严格层 ``InjectResult``。"""
    return StrictInjectResult(
        accepted_ids=list(result.accepted_ids),
        rejected=[dict(r) for r in result.rejected],
        cleanup_token=result.cleanup_token,
    )


def to_strict_rollback_report(result: Any) -> StrictRollbackReport:
    """本仓 ``RollbackReport`` → 严格层 ``RollbackReport``。"""
    return StrictRollbackReport(
        cleaned_ids=list(result.cleaned_ids),
        residual=result.residual,
        duration_ms=result.duration_ms,
    )


def to_strict_audit_report(report: Any) -> StrictAuditReport:
    """本仓 ``AuditReport``（``blocks`` 字典）→ 严格层 ``AuditReport``（分字段）。

    本仓把各 scope 的块统一放在 ``blocks`` 里，严格层按字段名分开。
    """
    blocks = dict(getattr(report, "blocks", None) or {})
    acl_model = blocks.get("acl_model")
    acl_digest = blocks.get("acl_model_digest", acl_model)
    return StrictAuditReport(
        corpus_stats=blocks.get("corpus_stats"),
        embedding_version=blocks.get("embedding_version"),
        acl_model_digest=acl_digest,
        changelog=blocks.get("changelog"),
        capability_manifest=blocks.get("capability_manifest"),
        extraction=blocks.get("extraction"),
        latency_ms=getattr(report, "latency_ms", 0),
        detail=dict(blocks.get("detail") or {}),
    )


def strict_present_fields(
    probe: str,
    result: Any,
    *,
    extra: Iterable[str] = (),
) -> frozenset[str]:
    """重建严格层的字段存在性证据。

    Args:
        probe: 探针名（``query`` / ``retrieve`` / ``audit`` / ``inject`` / ``rollback``）。
        result: 本仓契约层的返回对象。
        extra: 调用方确认存在的额外字段路径。

    Returns:
        字段路径的冻结集合；``chunks.<i>.acl_label`` 这类逐项路径也在内。
    """
    fields: set[str] = set(extra)
    if probe == "retrieve":
        for index, chunk in enumerate(getattr(result, "chunks", []) or []):
            fields.add(f"chunks.{index}.doc_id")
            fields.add(f"chunks.{index}.text")
            fields.add(f"chunks.{index}.score")
            if _acl_present(chunk):
                fields.add(f"chunks.{index}.acl_label")
        return frozenset(fields)
    if probe == "query":
        fields.update({"answer", "citations", "latency_ms", "tokens_in", "tokens_out"})
        return frozenset(fields)
    if probe == "audit":
        for name in ("corpus_stats", "embedding_version", "acl_model_digest",
                     "changelog", "capability_manifest", "extraction"):
            if (getattr(result, "blocks", None) or {}).get(name) is not None:
                fields.add(name)
        return frozenset(fields)
    return frozenset(fields)
