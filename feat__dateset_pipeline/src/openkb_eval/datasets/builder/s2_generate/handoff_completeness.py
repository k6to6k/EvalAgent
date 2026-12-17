"""Additional S3 QA-D1 requirements beyond the S4 structural schema."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from openkb_eval.datasets.builder.s2_generate.handoff_provenance import validate_external_evidence
from openkb_eval.datasets.builder.s2_generate.point_revision import check_claims
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import validate_ranking_unit
from openkb_eval.datasets.builder.s2_generate.receiver_contract import check_wire_fields
from openkb_eval.datasets.builder.s2_generate.source_evidence import SourceIndex

HANDOFF_PROFILE = "qad1-formal-handoff/1"
QAD1_ID = re.compile(r"QAD1-(?!0000)[0-9]{4}")
DIFFICULTIES = frozenset({"easy", "medium", "hard"})


def _required_fields(obj: Mapping[str, Any], path: str, fields: Mapping[str, type]) -> list[str]:
    missing = []
    for key, kind in fields.items():
        value = obj.get(key)
        if not isinstance(value, kind) or not value or (isinstance(value, str) and not value.strip()):
            missing.append(f"{path}{key}")
    return missing


_SENTENCE = re.compile(r"[^。！？!?\n]+")
_SHARED_CONDITION = re.compile(
    r"(?:相同|一致)的[，,][^；;]*[；;]\s*(?P<right>[^，,；;]{1,36}"
    r"(?:不同|不一致|不相同)的\s*[，,])"
)
_DETACHED_DURATION = re.compile(
    r"^(?:其|上述|相关)?(?:保存记录|记录保存|留存记录|记录留存)"
    r"(?:的期限|期限)?(?:自|从|不少于|不得少于|至少)"
)


def _check_comparison_points(unit: Mapping[str, Any], evidence: Mapping[str, Any]) -> None:
    """Reject explicit scope-loss patterns without rewriting points or predicting NLI."""
    traces = {row["unit_id"]: row for row in evidence["trace_chunks"]}
    spans_by_doc: dict[str, list[str]] = {}
    for span in unit["gold"]["gold_spans"]:
        spans_by_doc.setdefault(span["doc_id"], []).append(span["span"])
    is_comparison = unit["metadata"].get("question_type") == "同文档对比"
    for index, row in enumerate(evidence["answer_point_bindings"], start=1):
        point = row["point"].strip().rstrip("。！？!?")
        # A bare retention deadline cannot identify which compared party it applies to.
        if is_comparison and _DETACHED_DURATION.match(point):
            raise ValueError(f"HANDOFF_COMPARISON_SCOPE_MISSING:point={index}")
        bound_rows = [traces[ref] for ref in row["unit_ids"]]
        sources = {chunk["text"] for chunk in bound_rows}
        for chunk in bound_rows:
            sources.update(spans_by_doc.get(chunk["doc_id"], []))
        for source in sources:
            for sentence in _SENTENCE.findall(source):
                contrast = _SHARED_CONDITION.search(sentence)
                if contrast is not None and sentence[contrast.start("right"):].strip() == point:
                    raise ValueError(f"HANDOFF_COMPARISON_SCOPE_MISSING:point={index}")


_ARTICLE_NUMBER = re.compile(r"^(?:[0-9]+[.、．]|[（(][一二三四五六七八九十0-9]+[）)])\s*")
_NONLOCAL_SCOPE = re.compile(
    r"^(?:上述|上列|前述|前款|上款|下列|以下|其中|该项|该情形|该情况|所称|其余)"
)


def _check_point_completeness(points: list[str]) -> None:
    """Reject bare introductions and fragments that visibly depend on omitted text."""
    for index, raw in enumerate(points, start=1):
        point = _ARTICLE_NUMBER.sub("", raw.strip())
        if point.endswith(("：", ":")):
            raise ValueError(f"HANDOFF_ANSWER_POINT_LIST_INCOMPLETE:point={index}")
        if _NONLOCAL_SCOPE.match(point):
            raise ValueError(f"HANDOFF_ANSWER_POINT_SCOPE_UNRESOLVED:point={index}")


def validate_handoff_unit(
    unit: Mapping[str, Any], evidence_row: Mapping[str, Any] | None, *,
    require_distractor: bool = False, sources: SourceIndex | None = None,
) -> None:
    """Validate a formal submission; ordinary QA may have no ranking negatives."""
    missing = _required_fields(unit, "", {
        "unit_id": str, "dataset": str, "difficulty": str, "question": str,
        "contexts": list, "gold": dict, "metadata": dict,
    })
    gold, metadata = unit.get("gold"), unit.get("metadata")
    if isinstance(gold, dict):
        missing += _required_fields(gold, "gold.", {
            "answer_points": list, "gold_doc_ids": list, "gold_spans": list,
            "relevance_grades": list,
        })
        # Keep the wire field and type; the ordinary QA form may explicitly be [].
        if not isinstance(gold.get("ranking_annotations"), list):
            missing.append("gold.ranking_annotations")
    if isinstance(metadata, dict):
        missing += _required_fields(metadata, "metadata.", {
            "created_at": str, "scenario": str, "evidence_ref": dict,
        })
    if missing or not isinstance(gold, dict):
        raise ValueError("HANDOFF_FIELD_MISSING_OR_INVALID: " + ", ".join(missing))
    if not QAD1_ID.fullmatch(unit["unit_id"]):
        raise ValueError("HANDOFF_UNIT_ID_INVALID")
    if unit["dataset"] != "QA-D1" or unit["difficulty"] not in DIFFICULTIES:
        raise ValueError("HANDOFF_DATASET_OR_DIFFICULTY_INVALID")
    if not all(isinstance(p, str) and p.strip() for p in gold["answer_points"]):
        raise ValueError("HANDOFF_ANSWER_POINTS_INVALID")
    check_wire_fields(unit)
    if evidence_row is None:
        raise ValueError("HANDOFF_EVIDENCE_ROW_MISSING")
    validate_ranking_unit(unit, require_distractor=require_distractor)
    validate_external_evidence(unit, evidence_row, sources=sources)
    _check_comparison_points(unit, evidence_row)
    _check_point_completeness(gold["answer_points"])
    check_claims(unit["question"], gold["answer_points"])
