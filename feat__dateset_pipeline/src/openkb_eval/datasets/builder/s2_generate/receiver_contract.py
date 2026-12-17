"""Pinned S2 wire contract for D1/D2. Historical demo conversion is separate."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from .ranking_contexts import validate_ranking_unit

CONTRACT_DIR = Path(__file__).parent / "contracts" / "v13"
ENVELOPE_SHA = "7e8935caeb5d4e04d3cfd0e6bcbc5db2e28f66eda78febce974903af884c65ca"
UNIT_SHA = "8aa95873e7924a2b770adad39a554d1054e1c80ba92a57bfa7d1075b83aa71e0"
SCENARIOS = {"QA-D1": ("same_domain", "同域"), "QA-D2": ("cross_domain", "跨域")}


def _load(name: str, digest: str) -> dict[str, Any]:
    try:
        path = CONTRACT_DIR / (name + ".schema.json")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("HANDOFF_RECEIVER_SCHEMA_UNAVAILABLE") from exc
    if path.is_symlink() or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("HANDOFF_RECEIVER_SCHEMA_DIGEST_MISMATCH")
    schema: dict[str, Any] = json.loads(raw)
    return schema


def check_receiver(data: dict[str, Any]) -> None:
    """Read both originals on each gate, including post-ZIP. No demo fallback."""
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise ValueError("HANDOFF_RECEIVER_SCHEMA_UNAVAILABLE") from exc
    envelope = Draft202012Validator(_load("source-envelope", ENVELOPE_SHA))
    unit = Draft202012Validator(_load("unit", UNIT_SHA))
    if not envelope.is_valid(data) or not all(unit.is_valid(u) for u in data["units"]):
        raise ValueError("HANDOFF_RECEIVER_SCHEMA_INVALID")
    manifest = data.get("source_manifest") or {}
    if manifest.get("schema_sha256", ENVELOPE_SHA) != ENVELOPE_SHA:
        raise ValueError("HANDOFF_DECLARED_SCHEMA_MISMATCH")
    seen: set[str] = set()
    for item in data["units"]:
        for text in [item.get("question"), *item.get("paraphrases", [])]:
            if not isinstance(text, str):
                continue
            key = " ".join(text.split()).casefold()
            if key in seen:
                raise ValueError("HANDOFF_QUERY_DUPLICATE")
            seen.add(key)


_PARAPHRASE_DIRECTION_PAIRS = (
    (r"(?<!不)符合", r"(?<!不)违反"),
    (r"继续", r"(?:终止|停止)"),
    (r"(?<!不)计入", r"不计入"),
)


def _check_paraphrase_direction(question: str, values: list[str]) -> None:
    """Flag explicit polarity reversals without changing or rejecting answers."""
    for value in values:
        for positive, negative in _PARAPHRASE_DIRECTION_PAIRS:
            q_pos = bool(re.search(positive, question))
            q_neg = bool(re.search(negative, question))
            v_pos = bool(re.search(positive, value))
            v_neg = bool(re.search(negative, value))
            if (q_pos and not q_neg and v_neg and not v_pos) or (
                q_neg and not q_pos and v_pos and not v_neg
            ):
                raise ValueError("HANDOFF_PARAPHRASE_DIRECTION_REVIEW")
        if re.search(r"哪两个(?:节点|时间点)", question) and re.search(
            r"(?:从何日|从哪天|何日).{0,12}(?:起算|开始).{0,12}(?:到何日|至何日|截止)", value
        ):
            raise ValueError("HANDOFF_PARAPHRASE_SCOPE_REVIEW")


def check_wire_fields(unit: Mapping[str, Any]) -> None:
    meta = unit["metadata"]
    original, label = SCENARIOS[unit["dataset"]]
    if (
        "source_type" in unit
        or "source_dataset" in unit
        or unit.get("scenario") != label
        or meta.get("scenario", original) != original
        or unit.get("source") not in ("synthetic", "human", "production")
        or meta.get("source", unit["source"]) != unit["source"]
    ):
        raise ValueError("HANDOFF_LAYER_MISMATCH")
    if "paraphrases" not in unit:
        raise ValueError("HANDOFF_PARAPHRASES_MISSING")
    values = unit["paraphrases"]
    if "paraphrases" in meta and values != meta["paraphrases"]:
        raise ValueError("HANDOFF_PARAPHRASES_CONFLICT")
    if (
        not isinstance(values, list)
        or not 2 <= len(values) <= 3
        or any(not isinstance(v, str) or not v.strip() for v in values)
    ):
        raise ValueError("HANDOFF_PARAPHRASES_INVALID")
    queries = [unit.get("question"), *values]
    if (
        not isinstance(queries[0], str)
        or not queries[0].strip()
        or len({" ".join(q.split()).casefold() for q in queries}) != len(queries)
    ):
        raise ValueError("HANDOFF_PARAPHRASES_INVALID")
    _check_paraphrase_direction(queries[0], values)
    for key in ("relevance_grades", "ranking_annotations"):
        if not isinstance(unit["gold"].get(key), list):
            raise ValueError("HANDOFF_GRADE_ARRAY_REQUIRED")


def project_unit(unit: dict[str, Any], *, source: str, paraphrases: list[str]) -> dict[str, Any]:
    """Explicit pre-packaging conversion only. Source is never inferred from null source_type."""
    result = deepcopy(unit)
    original, label = SCENARIOS[result["dataset"]]
    if (
        result.get("source_type") is not None
        or "source_dataset" in result
        or result.get("source", source) != source
        or result.get("scenario", label) != label
        or result.get("paraphrases", paraphrases) != paraphrases
    ):
        raise ValueError("HANDOFF_CONVERSION_CONFLICT")
    result.pop("source_type", None)
    result.update(source=source, scenario=label, paraphrases=deepcopy(paraphrases))
    result["metadata"].setdefault("scenario", original)
    for key in ("relevance_grades", "ranking_annotations"):
        grades = result["gold"].get(key)
        if isinstance(grades, dict):
            result["gold"][key] = [{"doc_id": k, "grade": v} for k, v in grades.items()]
    check_wire_fields(result)
    validate_ranking_unit(result, require_distractor=False)
    return result
