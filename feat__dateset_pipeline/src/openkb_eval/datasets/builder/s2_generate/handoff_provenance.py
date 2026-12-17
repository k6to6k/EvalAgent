"""S2 handoff timestamps and external evidence. No S3/S4 canonical hash is issued here."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from openkb_eval.datasets.builder.s2_generate.source_evidence import (
    QUOTE_REVIEW_CHARS,
    SourceIndex,
    compact_quotes,
    quote_windows,
    validate_quote_scope,
)

PROVENANCE_PROFILE = "qad1-handoff-provenance/1"
EVIDENCE_FILE = "evidence_chunks.jsonl"
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})")


def canonical_bytes(value: Any) -> bytes:
    """S2 sidecar identity only; explicitly not the receiver's canonical digest."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def normalize_created_at(value: Any) -> str:
    """Normalize an explicitly recorded instant, without guessing timezone or time of day."""
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value) or value.endswith("-00:00"):
        raise ValueError("CREATED_AT_INVALID: 需要明确时区的完整 ISO 8601 时间")
    # fromisoformat accepts some out-of-range offsets by normalizing them; reject those.
    if not value.endswith("Z") and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise ValueError("CREATED_AT_INVALID: 时区偏移非法")
    try:
        utc = datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise ValueError("CREATED_AT_INVALID: 时间或时区非法") from exc
    return utc.isoformat().removesuffix("+00:00") + "Z"


def resolve_created_at(case: Mapping[str, Any], trace: Mapping[str, Any], *,
                       required: bool = True) -> str | None:
    """Prefer actual construction record; fail on conflicting records, never use packaging time."""
    fields = case.get("fields")
    if fields is not None and not isinstance(fields, Mapping):
        raise ValueError("CREATED_AT_INVALID: fields 不是对象")
    sources = [v for v in ((fields or {}).get("created_at"), case.get("created_at"),
                           trace.get("generated_at")) if v is not None]
    if not sources:
        if required:
            raise ValueError("CREATED_AT_MISSING: 缺原始构造记录；不得使用打包时间补齐")
        return None
    normalized = {normalize_created_at(v) for v in sources}
    if len(normalized) != 1:
        raise ValueError("CREATED_AT_CONFLICT: 构造记录与生成 trace 不一致")
    return next(iter(normalized))


def validate_batch_provenance(record: Mapping[str, Any], units: list[dict[str, Any]]) -> None:
    """Check the S3 time declaration against the entire S2 envelope, not its release subset."""
    for key, error in (("recording_scope", "SCOPE_MISSING"), ("kind", "KIND_INVALID"),
                       ("limitation", "LIMITATION_MISSING")):
        text = record.get(key)
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"HANDOFF_CREATED_AT_{error}")
    if record.get("field") != "metadata.created_at":
        raise ValueError("HANDOFF_CREATED_AT_FIELD_INVALID")
    verified = record.get("independently_verified_creation_time")
    if type(verified) is not bool or (record["kind"].strip() == "s2_fixed_batch_value" and verified):
        raise ValueError("HANDOFF_CREATED_AT_VERIFICATION_INVALID")
    instant = normalize_created_at(record.get("batch_constructed_at"))
    if (record.get("value") != instant or not units
            or any(not isinstance(u, dict) or not isinstance(u.get("metadata"), dict)
                   or u["metadata"].get("created_at") != instant for u in units)):
        raise ValueError("HANDOFF_CREATED_AT_PROVENANCE_MISMATCH")
    ids = [u.get("unit_id") for u in units]
    if not all(isinstance(i, str) and i.strip() for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("HANDOFF_CREATED_AT_CASES_INVALID")
    # S3 accepts an explicit list or all_units + count. Never ignore a conflicting declaration.
    if "case_ids" in record:
        listed = record["case_ids"]
        if (not isinstance(listed, list) or len(listed) != len(ids)
                or not all(isinstance(i, str) for i in listed) or set(listed) != set(ids)):
            raise ValueError("HANDOFF_CREATED_AT_CASES_INVALID")
    compact = "case_ids" not in record or "case_ids_scope" in record or "case_count" in record
    if compact and (record.get("case_ids_scope") != "all_units"
                    or type(record.get("case_count")) is not int or record["case_count"] != len(ids)):
        raise ValueError("HANDOFF_CREATED_AT_CASES_INVALID")


def build_batch_provenance(units: list[dict[str, Any]], *, construction_record: Mapping[str, Any]) -> dict[str, Any]:
    """Extend an original S2 batch record without creating timestamps or overwriting pilot history."""
    claim = {
        "field": "metadata.created_at",
        "value": normalize_created_at(construction_record.get("batch_constructed_at")),
        "case_ids": [u["unit_id"] for u in units],
        "kind": "s2_fixed_batch_value",
        "independently_verified_creation_time": False,
        "limitation": "S2 批次统一构造时间，非逐题实际创建时间，无独立时间源。",
    }
    record = {**claim, **construction_record}
    if record["kind"] != claim["kind"]:
        raise ValueError("HANDOFF_CREATED_AT_KIND_INVALID")
    validate_batch_provenance(record, units)
    return record


def evidence_reference(row: Mapping[str, Any]) -> dict[str, str]:
    return {"file": EVIDENCE_FILE, "unit_id": row["unit_id"],
            "row_sha256": hashlib.sha256(canonical_bytes(row)).hexdigest()}


def validate_external_evidence(
    unit: Mapping[str, Any], row: Mapping[str, Any], *, sources: SourceIndex | None = None,
) -> None:
    """Validate the declared evidence without treating full contexts as selected chunks."""
    metadata, gold = unit.get("metadata"), unit.get("gold")
    if not isinstance(metadata, Mapping) or not isinstance(gold, Mapping):
        raise ValueError("EVIDENCE_UNIT_INVALID")
    created_at = metadata.get("created_at")
    if normalize_created_at(created_at) != created_at:
        raise ValueError("CREATED_AT_NOT_UTC_Z")
    if "trace_chunks" in metadata or "answer_point_bindings" in metadata:
        raise ValueError("EVIDENCE_INLINE_FORBIDDEN")
    if row.get("unit_id") != unit.get("unit_id") or metadata.get("evidence_ref") != evidence_reference(row):
        raise ValueError("EVIDENCE_REF_MISMATCH")
    chunks, bindings = row.get("trace_chunks"), row.get("answer_point_bindings")
    if not isinstance(chunks, list) or not chunks or not isinstance(bindings, list) or not bindings:
        raise ValueError("EVIDENCE_EMPTY")
    selected: dict[str, tuple[str, str]] = {}
    for chunk in chunks:
        if not isinstance(chunk, Mapping):
            raise ValueError("EVIDENCE_CHUNK_INVALID")
        uid, doc, text = chunk.get("unit_id"), chunk.get("doc_id"), chunk.get("text")
        if (not isinstance(uid, str) or not uid.strip() or uid in selected
                or not isinstance(doc, str) or doc not in gold["gold_doc_ids"]
                or not isinstance(text, str) or not text.strip()):
            raise ValueError("EVIDENCE_CHUNK_INVALID")
        contexts = unit.get("contexts") or []
        if not any(c.get("doc_id") == doc and text in c.get("text", "") for c in contexts):
            raise ValueError("EVIDENCE_CHUNK_NOT_IN_GOLD_CONTEXT")
        selected[uid] = doc, text
    windows = quote_windows(chunks, sources) if sources is not None else []
    if sources is not None:
        full = {c['doc_id']: c['text'] for c in unit['contexts']}
        for chunk in chunks:
            doc = chunk['doc_id']
            if sources[doc, chunk['chunk_id']][0] not in full[doc]:
                raise ValueError('SOURCE_BLOCK_CONTEXT_MISMATCH')
    for span in gold["gold_spans"]:
        if sources is not None and len(span['span']) > QUOTE_REVIEW_CHARS:
            raise ValueError('GOLD_QUOTE_TOO_LONG_REVIEW_REQUIRED')
        if not any(doc == span["doc_id"] and span["span"] in text
                   for doc, text in [*selected.values(), *windows]):
            raise ValueError("EVIDENCE_GOLD_SPAN_NOT_IN_SELECTED_CHUNKS")
    if sources is not None:
        validate_quote_scope(gold['gold_spans'], chunks, sources)
    points: list[str] = []
    for binding in bindings:
        if not isinstance(binding, Mapping):
            raise ValueError("EVIDENCE_POINT_BINDING_INVALID")
        point, ids = binding.get("point"), binding.get("unit_ids")
        if (not isinstance(point, str) or not point.strip() or not isinstance(ids, list) or not ids
                or not all(isinstance(i, str) and i in selected for i in ids)):
            raise ValueError("EVIDENCE_POINT_BINDING_INVALID")
        if sources is not None:
            # Count coverage by actual binding, never by comparing array lengths.
            # For an extractive point, the human-visible quote must retain the fact;
            # for a paraphrase, check only the link to its selected evidence.
            bound = [selected[ref] for ref in ids]
            quotes = [s['span'] for s in gold['gold_spans'] for doc, text in bound
                      if s['doc_id'] == doc and (s['span'] in text or text in s['span'])]
            if not quotes or (any(point in text for _, text in bound)
                              and not any(point in quote for quote in quotes)):
                raise ValueError(f'GOLD_QUOTE_POINT_UNCOVERED:point={len(points) + 1}')
        points.append(point)
    if points != gold.get("answer_points"):
        raise ValueError("EVIDENCE_POINTS_MISMATCH")


def externalize_evidence(
    unit: Mapping[str, Any], *, created_at: str, sources: SourceIndex | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a new handoff unit and its evidence row; do not modify the source unit."""
    metadata = dict(unit["metadata"])
    utc = normalize_created_at(created_at)
    if metadata.get("created_at") is not None and normalize_created_at(metadata["created_at"]) != utc:
        raise ValueError("CREATED_AT_CONFLICT")
    row = {"unit_id": unit["unit_id"], "trace_chunks": metadata.pop("trace_chunks", None),
           "answer_point_bindings": metadata.pop("answer_point_bindings", None)}
    metadata.update(created_at=utc, evidence_ref=evidence_reference(row))
    result = {**unit, "metadata": metadata}
    if sources is not None and isinstance(row['trace_chunks'], list):
        gold = unit['gold']
        result['gold'] = {**gold, 'gold_spans': compact_quotes(
            gold['gold_spans'], row['trace_chunks'], sources,
        )}
    validate_external_evidence(result, row, sources=sources)
    return result, row
