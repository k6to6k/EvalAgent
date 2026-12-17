"""QA-D1 排序送审输入：已复核标签、全文快照与 contexts 的闭合检查。

不推算标签，不自动挑干扰项，不生成或继承 S3 签名。全文属性需要来源方明确
声明；本层复算实际正文的指纹，并在有独立快照时核对正文字节。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

RANKING_PROFILE = "qad1-ranking-s2/1"


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fail(code: str, detail: str) -> None:
    raise ValueError(f"{code}: {detail}")


def _doc_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.strip() == value


def _grade_map(rows: Any, grades: tuple[int, ...], field: str) -> dict[str, int]:
    if isinstance(rows, list):
        if any(not isinstance(row, Mapping) for row in rows):
            _fail("RANKING_LABEL_INVALID", field)
        pairs = [(row.get("doc_id"), row.get("grade")) for row in rows]
    elif isinstance(rows, Mapping):
        pairs = list(rows.items())
    else:
        _fail("RANKING_LABEL_MISSING", field)
        return {}
    out: dict[str, int] = {}
    for doc_id, grade in pairs:
        if not _doc_id(doc_id) or type(grade) is not int or grade not in grades:
            _fail("RANKING_LABEL_INVALID", field)
        if doc_id in out:
            _fail("RANKING_LABEL_DUPLICATE", doc_id)
        out[doc_id] = grade
    return out


def _validate_labels(
    gold: Mapping[str, Any], *, require_distractor: bool
) -> tuple[dict[str, int], dict[str, int]]:
    ids = gold.get("gold_doc_ids")
    if not isinstance(ids, list) or not ids or not all(_doc_id(i) for i in ids):
        _fail("RANKING_GOLD_IDS_INVALID", "gold_doc_ids")
    if len(set(ids)) != len(ids):
        _fail("RANKING_GOLD_IDS_INVALID", "duplicate gold_doc_ids")
    relevance = _grade_map(gold.get("relevance_grades"), (2, 3), "relevance_grades")
    ranking = _grade_map(gold.get("ranking_annotations"), (0, 1), "ranking_annotations")
    if set(relevance) != set(ids):
        _fail("RANKING_GOLD_GRADE_COVERAGE", "relevance_grades != gold_doc_ids")
    if 3 not in relevance.values():
        _fail("RANKING_DIRECT_GOLD_MISSING", "QA-D1 至少需要一篇已复核的直接答案文档")
    if require_distractor and not ranking:
        _fail("RANKING_DISTRACTOR_MISSING", "ranking_annotations")
    if set(ids) & ranking.keys():
        _fail("RANKING_GOLD_OVERLAP", "同一 doc_id 不得既是金标又是干扰项")
    return relevance, ranking


def validate_ranking_unit(unit: Mapping[str, Any], *, require_distractor: bool = True) -> None:
    """校验标签、全文上下文与金标片段；只有排序专项要求干扰项。"""
    gold = unit.get("gold")
    if not isinstance(gold, Mapping):
        _fail("RANKING_GOLD_MISSING", "gold")
    relevance, ranking = _validate_labels(gold, require_distractor=require_distractor)
    contexts = unit.get("contexts")
    if not isinstance(contexts, list) or not contexts:
        _fail("RANKING_CONTEXTS_MISSING", "contexts")
    seen: dict[str, str] = {}
    digests: set[str] = set()
    for ctx in contexts:
        if not isinstance(ctx, Mapping) or not _doc_id(ctx.get("doc_id")):
            _fail("RANKING_CONTEXT_ID_INVALID", "contexts")
        doc_id = ctx["doc_id"]
        if doc_id in seen:
            _fail("RANKING_CONTEXT_DUPLICATE", doc_id)
        text, acl = ctx.get("text"), ctx.get("acl_context")
        if (not isinstance(text, str) or not text.strip()
                or text.strip() in {"见 run 目录", "见快照", "见附件"}
                or not isinstance(acl, Mapping) or acl.get("completeness") != "full_document"):
            _fail("RANKING_CONTEXT_NOT_FULL", doc_id)
        digest = text_sha256(text)
        if ctx.get("sha256") != digest:
            _fail("RANKING_CONTEXT_SHA_MISMATCH", doc_id)
        if digest in digests:
            _fail("RANKING_CONTEXT_DUPLICATE_TEXT", doc_id)
        digests.add(digest)
        seen[doc_id] = text
    expected = relevance.keys() | ranking.keys()
    if expected - seen.keys():
        _fail("EVIDENCE_DOCUMENT_UNKNOWN", ", ".join(sorted(expected - seen.keys())))
    if seen.keys() - expected:
        _fail("RANKING_CONTEXT_UNLABELLED", ", ".join(sorted(seen.keys() - expected)))
    span_docs = set()
    spans = gold.get("gold_spans")
    if not isinstance(spans, list) or not spans:
        _fail("RANKING_GOLD_SPAN_MISSING", "gold_spans")
    for span in spans:
        if not isinstance(span, Mapping):
            _fail("RANKING_GOLD_SPAN_INVALID", "gold_spans")
        doc_id, text = span.get("doc_id"), span.get("span")
        if (not _doc_id(doc_id) or doc_id not in relevance or not isinstance(text, str)
                or not text.strip() or text not in seen[doc_id]):
            _fail("RANKING_GOLD_SPAN_UNBOUND", str(doc_id))
        span_docs.add(doc_id)
    if span_docs != relevance.keys():
        _fail("RANKING_GOLD_SPAN_COVERAGE", "gold_spans != gold_doc_ids")


def attach_ranking_contexts(
    unit: Mapping[str, Any],
    *,
    relevance_grades: list[dict[str, Any]],
    ranking_annotations: list[dict[str, Any]],
    document_snapshots: Mapping[str, Mapping[str, Any]],
    require_distractor: bool = True,
) -> dict[str, Any]:
    """用经复核的分级和已获准全文组装新版单元；不修改传入单元。

    快照：{doc_id: {text, sha256, completeness: 'full_document', ...}}。
    有上下文的旧单元仍要求金标全文覆盖原选块；不将独立快照当作 contexts。
    """
    gold = {**unit["gold"], "relevance_grades": relevance_grades,
            "ranking_annotations": ranking_annotations}
    relevance, ranking = _validate_labels(gold, require_distractor=require_distractor)
    contexts = []
    for doc_id in [*gold["gold_doc_ids"], *ranking]:
        snap = document_snapshots.get(doc_id)
        if snap is None:
            _fail("RANKING_SNAPSHOT_MISSING", doc_id)
        if not isinstance(snap, Mapping) or snap.get("doc_id", doc_id) != doc_id:
            _fail("RANKING_SNAPSHOT_ID_MISMATCH", doc_id)
        acl = snap.get("acl_context")
        if acl is not None and not isinstance(acl, Mapping):
            _fail("RANKING_SNAPSHOT_ACL_INVALID", doc_id)
        contexts.append({
            "doc_id": doc_id, "text": snap.get("text"), "sha256": snap.get("sha256"),
            **{k: snap[k] for k in ("title", "version", "page", "source_url", "license",
                                       "domain", "valid_from", "valid_until") if k in snap},
            "acl_context": {**(snap.get("acl_context") or {}), "completeness": snap.get("completeness")},
        })
    result = {**unit, "gold": {**gold, "relevance_grades": relevance,
                              "ranking_annotations": ranking}, "contexts": contexts}
    validate_ranking_unit(result, require_distractor=require_distractor)
    by_id = {ctx["doc_id"]: ctx["text"] for ctx in contexts}
    for old in unit.get("contexts") or []:
        if old["doc_id"] not in relevance or not old.get("text"):
            continue
        old_acl = old.get("acl_context") or {}
        assembled = old_acl.get("completeness") == "chunk_level_not_full_document"
        pieces = old["text"].splitlines() if assembled else [old["text"]]
        if any(s and s not in by_id[old["doc_id"]] for s in pieces):
            _fail("RANKING_GOLD_CONTEXT_VERSION_MISMATCH", old["doc_id"])
    return result
