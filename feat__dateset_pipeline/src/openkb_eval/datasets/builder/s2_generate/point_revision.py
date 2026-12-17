"""S2 point-only revisions: never infer new evidence or inherit an S3 verdict."""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from .handoff_provenance import evidence_reference, validate_external_evidence


def check_claims(question: str, points: list[str]) -> None:
    """Flag specific fragments for author review; not an entailment classifier."""
    if not points or any(not isinstance(x, str) or not x.strip() for x in points):
        raise ValueError("HANDOFF_EMPTY_CLAIM")
    normalized = ["".join(x.split()).rstrip("。；;") for x in points]
    if len(set(normalized)) != len(points):
        raise ValueError("HANDOFF_DUPLICATE_CLAIM")
    if (
        re.search(r"还(?:缺|需|须).{0,12}条件", question)
        and re.search(r"已.{0,20}(提交|提出).{0,10}申请", question)
        and any(
            re.search(r"(?:应当|须|应).{0,22}(?:提出|提交).{0,10}申请[，,；;]", x)
            for x in normalized
        )
    ):
        raise ValueError("HANDOFF_GIVEN_PREMISE_REVIEW")
    if re.search(r"哪两个(?:时间)?节点|起止节点", question) and any(
        re.search(r"之日(?:起)?[，,]?至.{1,48}之日", x) for x in normalized
    ):
        raise ValueError("HANDOFF_SPLIT_ENDPOINTS_REVIEW")


def check_d2_claims(question: str, points: list[str]) -> None:
    check_claims(question, points)
    if re.search(r"时间段|起止日期", question) and any(
        re.fullmatch(r"(?:\d{4}年)?\d+月\d+日至(?:\d{4}年)?\d+月\d+日[。]?", p) for p in points
    ):
        raise ValueError("D2_DATE_WITHOUT_SUBJECT_REVIEW")
    # Don't impose a point count limit. An entire list of isolated labels lacks the
    # relation being evaluated; a real multi-part answer can have any number of claims.
    if (
        len(points) > 1
        and re.search(r"哪些|哪几", question)
        and all(
            re.fullmatch(r".+(?:局|委员会|部门|平台|小程序|税务窗口|服务厅|中心|科室)", p)
            and not re.search(r"应当|负责|通过|包括|印发|由|向|接受|可以|须", p)
            for p in points
        )
    ):
        raise ValueError("D2_BARE_LIST_REVIEW")


def revise_points(
    unit: dict[str, Any],
    evidence: dict[str, Any],
    *,
    revision: str,
    claims: list[tuple[str, list[str]]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Rebuild bindings from reviewed selections rather than truncating or zipping old rows."""
    validate_external_evidence(unit, evidence)
    if not revision.strip() or revision == unit["metadata"].get("source_revision"):
        raise ValueError("HANDOFF_NEW_REVISION_REQUIRED")
    points = [point for point, _ in claims]
    check = check_d2_claims if unit["dataset"] == "QA-D2" else check_claims
    check(unit["question"], points)
    updated, row = deepcopy(unit), deepcopy(evidence)
    bindings = []
    for point, refs in claims:
        if not refs or len(set(refs)) != len(refs):
            raise ValueError("EVIDENCE_POINT_BINDING_INVALID")
        bindings.append({"point": point, "unit_ids": list(refs)})
    row["answer_point_bindings"] = bindings
    updated["gold"]["answer_points"] = points
    updated["metadata"].update(source_revision=revision, evidence_ref=evidence_reference(row))
    validate_external_evidence(updated, row)
    return updated, row


def local_binding(binding: dict[str, Any], trace: dict[str, Any]) -> dict[str, Any]:
    """Re-anchor a single-window claim. Ambiguous or paraphrased text uses its full verified window."""
    if binding["unit_ids"] != [trace["unit_id"]]:
        raise ValueError("D2_EXPLICIT_MULTI_WINDOW_BINDING_REQUIRED")
    start, end = trace["char_range"]
    text, point = trace["text"], binding["point"]
    if not point.strip() or end - start != len(text):
        raise ValueError("D2_BINDING_RANGE_MISMATCH")
    if text.count(point) == 1:
        start += text.index(point)
        text, end = point, start + len(point)
    return {
        "point": point,
        "unit_ids": list(binding["unit_ids"]),
        "unit_id": trace["unit_id"],
        "doc_id": trace["doc_id"],
        "chunk_id": trace["chunk_id"],
        "char_range": [start, end],
        "evidence_span": text,
    }
