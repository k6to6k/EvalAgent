"""S2 checks for the QA-D2 case + v2 envelope bundle. Never infer externality."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .handoff_provenance import (
    normalize_created_at,
    validate_batch_provenance,
    validate_external_evidence,
)
from .models import QAD2CandidateCase
from .point_revision import check_d2_claims
from .ranking_contexts import validate_ranking_unit
from .receiver_contract import check_receiver, check_wire_fields
from .source_evidence import read_sources, validate_quote_scope, verified_ranges


def check_times(record: dict[str, Any], units: list[dict[str, Any]]) -> None:
    """Accept a shared instant or S3's entries/value variants; reject ambiguous claims."""
    if not isinstance(record, dict):
        raise ValueError("D2_TIME_OBJECT_REQUIRED")
    if "entries" not in record and not isinstance(record.get("value"), dict):
        validate_batch_provenance(record, units)
        return
    if (
        record.get("field") != "metadata.created_at"
        or type(record.get("independently_verified_creation_time")) is not bool
        or not all(
            isinstance(record.get(k), str) and record[k].strip() for k in ("kind", "limitation")
        )
        or (
            record["kind"] in ("historical_trace_generated_at", "s2_fixed_batch_value")
            and record["independently_verified_creation_time"]
        )
    ):
        raise ValueError("D2_TIME_DISCLOSURE_INVALID")
    if "entries" in record:
        entries = record["entries"]
        if (
            "value" in record
            or not isinstance(entries, list)
            or not all(isinstance(x, dict) and isinstance(x.get("case_id"), str) for x in entries)
        ):
            raise ValueError("D2_TIME_ENTRIES_INVALID")
        values = {x["case_id"]: x.get("value") for x in entries}
        if len(values) != len(entries):
            raise ValueError("D2_TIME_DUPLICATE")
    else:
        values = record["value"]
    ids = [u["unit_id"] for u in units]
    if not ids or len(set(ids)) != len(ids) or set(ids) != values.keys():
        raise ValueError("D2_TIME_ROSTER_MISMATCH")
    for unit in units:
        value = values[unit["unit_id"]]
        if normalize_created_at(value) != value or value != unit["metadata"]["created_at"]:
            raise ValueError("D2_TIME_MISMATCH")


def check_projection(unit: dict[str, Any], candidate: dict[str, Any]) -> None:
    case, trace = candidate["case"], candidate["trace"]
    QAD2CandidateCase.model_validate(case, strict=True)
    meta, gold = unit["metadata"], unit["gold"]
    check_wire_fields(unit)
    if (
        unit.get("source") != case["source"]
        or unit["paraphrases"] != case["paraphrases"]
        or unit["dataset"] != "QA-D2"
        or unit["track"] != "PUBLIC"
        or unit["evaluation_k"] != 5
        or case["scenario"] != "cross_domain"
        or not case["answer_points"]
        or any(not x.strip() for x in case["answer_points"])
        or (trace.get("source") == "SELF_GEN" and case["source"] != "synthetic")
    ):
        raise ValueError("D2_LAYER_MISMATCH")
    if (
        unit["unit_id"] != case["case_id"]
        or trace["case_id"] != case["case_id"]
        or unit["question"] != case["question"]
        or unit["difficulty"] != case["difficulty"]
        or any(gold[k] != case[k] for k in ("answer_points", "gold_spans", "gold_doc_ids"))
        or gold["relevance_grades"] != case["relevance_grades"]
        or gold["ranking_annotations"] != (case.get("ranking_annotations") or [])
        or normalize_created_at(trace["generated_at"]) != meta["created_at"]
    ):
        raise ValueError("D2_CASE_PROJECTION_MISMATCH")
    check_d2_claims(unit["question"], gold["answer_points"])
    domain = unit.get("domain")
    if (
        not isinstance(domain, str)
        or not domain.strip()
        or re.fullmatch("[0-9a-fA-F]{8}", domain)
        or (trace.get("source_dataset") == "TAT-QA" and domain != "finance")
        or any(
            c.get("domain") != domain
            for c in unit["contexts"]
            if c["doc_id"] in gold["gold_doc_ids"]
        )
    ):
        raise ValueError("D2_DOMAIN_INVALID")
    validate_ranking_unit(unit, require_distractor=False)


def _distinct(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("D2_DUPLICATE_KEY")
    return obj


def validate_summary(summary: dict[str, Any], units: list[dict[str, Any]], readme: str) -> None:
    expected = {
        "unit_count": len(units),
        "point_count": sum(len(u["gold"]["answer_points"]) for u in units),
    }
    if any(type(summary.get(k)) is not int or summary[k] != v for k, v in expected.items()):
        raise ValueError('D2_SUMMARY_COUNT_MISMATCH')
    if re.search(r'无顶层\s*paraphrases|source_type\s*=\s*null|场景\s+cross_domain', readme):
        raise ValueError('D2_README_STALE_CONTRACT')
    for count, points in re.findall(r'当前包共\s*(\d+)\s*题[、，]\s*(\d+)\s*个答案要点', readme):
        if int(count) != expected['unit_count'] or int(points) != expected['point_count']:
            raise ValueError('D2_README_COUNT_MISMATCH')


def _check_bundle(stage: Path, data: dict[str, Any]) -> None:
    """Check final bytes and per-case identities independently of transport checksums."""

    def read(name: str) -> Any:
        return json.loads((stage / name).read_bytes(), object_pairs_hook=_distinct)

    files = {f.relative_to(stage).as_posix() for f in stage.rglob("*") if f.is_file()}
    sums = (stage / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
    actual = files - {"SHA256SUMS.txt"}
    manifest = read("MANIFEST.json")
    declared = manifest["files"]
    if (
        set(declared) != actual
        or len(declared) != len(actual)
        or len(sums) != len(actual)
        or {line.partition("  ")[2] for line in sums} != actual
    ):
        raise ValueError("D2_CHECKSUM_COVERAGE_MISMATCH")
    hashes = {
        name: hashlib.sha256((stage / name).read_bytes()).hexdigest()
        for name in actual - {"source-envelope.s2.json"}
    }
    if data["checksums"] != hashes:
        raise ValueError("D2_CHECKSUM_MISMATCH")
    units = data["units"]
    validate_summary(
        read("s2_check_results.json"), units, (stage / "README.md").read_text(encoding="utf-8")
    )
    roster = read(f"case_list_{len(units)}.json")
    if (
        roster["count"] != len(units)
        or len(roster["members"]) != len(units)
        or any(roster[k] != data[k] for k in ("batch_id", "source_revision"))
    ):
        raise ValueError("D2_ROSTER_MISMATCH")
    docs = [
        json.loads(line, object_pairs_hook=_distinct)
        for line in (stage / "source_documents.jsonl").read_bytes().splitlines()
    ]
    texts = {doc["doc_id"]: doc["text"] for doc in docs}
    snaps = read("source_snapshot_manifest.json")["documents"]
    if len(texts) != len(docs) or set(texts) != set(snaps):
        raise ValueError("D2_SNAPSHOT_ROSTER_MISMATCH")
    for unit, member in zip(units, roster["members"], strict=True):
        raw = (json.dumps(unit, sort_keys=True, indent=2, ensure_ascii=False) + chr(10)).encode()
        if (
            member["unit_id"] != unit["unit_id"]
            or member["difficulty"] != unit["difficulty"]
            or member["gold_doc_ids"] != unit["gold"]["gold_doc_ids"]
            or member["unit_sha256"] != hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError("D2_MEMBER_MISMATCH")
        for ctx in unit["contexts"]:
            doc_id = ctx["doc_id"]
            if texts[doc_id] != ctx["text"] or snaps[doc_id]["snapshot_sha256"] != ctx["sha256"]:
                raise ValueError("D2_SNAPSHOT_MISMATCH")


def _check_binding(
    question: str,
    binding: dict[str, Any],
    local: dict[str, Any],
    refs: dict[str, Any],
    *,
    enforce_scope: bool = True,
) -> None:
    """Check local evidence coordinates, not just the number of points."""
    if (
        any(binding[k] != local[k] for k in ("point", "unit_ids"))
        or local["unit_id"] not in binding["unit_ids"]
    ):
        raise ValueError("D2_BINDING_MISMATCH")
    trace = refs[local["unit_id"]]
    start, end = local["char_range"]
    left, right = trace["char_range"]
    if (
        type(start) is not int
        or type(end) is not int
        or not left <= start < end <= right
        or any(local[k] != trace[k] for k in ("doc_id", "chunk_id"))
        or trace["text"][start - left : end - left] != local["evidence_span"]
    ):
        raise ValueError("D2_BINDING_RANGE_MISMATCH")
    if len(binding["unit_ids"]) == 1:
        point = binding["point"]
        if point in trace["text"] and point not in local["evidence_span"]:
            raise ValueError("D2_STALE_POINT_LOCATOR")
        if _numbers(point) - _numbers(local["evidence_span"]):
            raise ValueError("D2_LOCATOR_NUMBER_MISMATCH")
    bound_text = " ".join(refs[i]["text"] for i in binding["unit_ids"])
    if enforce_scope:
        check_point_scope(question, binding["point"], bound_text)


def _numbers(text: str) -> set[str]:
    grouped = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)
    return set(re.findall(r'(?<![0-9.])[0-9]+(?:[.][0-9]+)?(?![0-9]|[.][0-9])', grouped))


def check_point_scope(question: str, point: str, evidence: str) -> None:
    """Conservative review triggers, not a replacement for S3 semantic checks."""
    point = point.strip().rstrip("。")
    if not point or not evidence.strip():
        raise ValueError("D2_EMPTY_POINT_OR_EVIDENCE")
    if point in question and re.search(r"向谁|哪些|什么|多少|如何|多高|要求", question):
        raise ValueError("D2_QUESTION_ECHO_REVIEW")
    # Only flag when the question asks for a narrow fact, not a second criterion.
    rules = (
        (r"由哪|由谁|哪个机构", r"经.+申报.+评审", r"流程|步骤|程序"),
        (r"场所|哪里|哪些人查阅", r"^依据", r"依据|原则"),
        (r"最多|数量上限|比例|上限", r"须有.+基础|择优推荐|申请兑付", r"基础|推荐方式|兑付|条件"),
        (r"时间段|多长时间|多久", r"^适用于|方可申请", r"适用|前提|条件"),
        (r"确需.+如何办理", r"^不得随意", r"能否|禁止|可否"),
        (r"培训内容", r"^机构应规范开展业务", r"业务规范|机构管理"),
    )
    for ask, extra, exception in rules:
        if (
            re.search(ask, question)
            and re.search(extra, point)
            and not re.search(exception, question)
        ):
            raise ValueError("D2_POINT_SCOPE_REVIEW")
    if (
        re.search(r"what (?:two |three )?(?:measures|metrics|inputs)", question, re.I)
        and point.rstrip(".") == evidence.strip().rstrip(".")
        and re.search(r"using the .+ method", point, re.I)
    ):
        raise ValueError("D2_POLICY_RESTATEMENT_REVIEW")
    # Never invent a numeric fact: respect digit boundaries, including decimals.
    if _numbers(point) - _numbers(evidence):
        raise ValueError("D2_POINT_NUMBER_REVIEW")


def check_d2_package(stage: Path) -> list[str]:
    """Check S2 bundles only, not raw generation runs or unrelated handoffs."""
    path = stage / "source-envelope.s2.json"
    try:
        manifest_file = stage / "MANIFEST.json"
        roster = (
            json.loads(manifest_file.read_bytes(), object_pairs_hook=_distinct).get(
                "expected_case_ids"
            )
            if manifest_file.is_file()
            else None
        )
        expected = isinstance(roster, list) and any(str(i).startswith("QAD2-") for i in roster)
        if not path.is_file():
            return (
                ["D2_ENVELOPE_MISSING"]
                if expected and (stage / "evidence_chunks.jsonl").is_file()
                else []
            )
        data = json.loads(path.read_bytes(), object_pairs_hook=_distinct)
        units = data["units"]
        if not any(
            x.get("dataset") == "QA-D2" or str(x.get("unit_id")).startswith("QAD2-") for x in units
        ):
            return ["D2_ROSTER_MISMATCH"] if expected else []
        check_receiver(data)
        _check_bundle(stage, data)
        ids = [u["unit_id"] for u in units]
        manifest = json.loads((stage / "MANIFEST.json").read_bytes())
        if manifest["expected_case_ids"] != ids or len(set(ids)) != len(ids):
            return ["D2_ROSTER_MISMATCH"]
        check_times(
            json.loads(
                (stage / "created_at_provenance.json").read_bytes(), object_pairs_hook=_distinct
            ),
            units,
        )
        cases = (stage / "candidates.jsonl").read_bytes().splitlines()
        evidence = (stage / "evidence_chunks.jsonl").read_bytes().splitlines()
        sources = read_sources(stage)
        if len(cases) != len(ids) or len(evidence) != len(ids):
            return ["D2_ROSTER_MISMATCH"]
        for unit, raw, line in zip(units, cases, evidence, strict=True):
            candidate = json.loads(raw, object_pairs_hook=_distinct)
            check_projection(unit, candidate)
            if (
                candidate["trace"].get("source_revision") != data["source_revision"]
                or unit["metadata"].get("source_revision") != data["source_revision"]
            ):
                return ["D2_REVISION_MISMATCH"]
            single = stage / "cases" / candidate["case"]["case_id"] / "candidate.json"
            if json.loads(single.read_bytes(), object_pairs_hook=_distinct) != candidate["case"]:
                return ["D2_SINGLE_CASE_MISMATCH"]
            row = json.loads(line, object_pairs_hook=_distinct)
            # D2 paragraph windows contain local wrappers. The selected text, not
            # the synthetic wrapper, must exist literally in both source and context.
            validate_external_evidence(unit, row)
            traces = row["trace_chunks"]
            verified_ranges(traces, sources)
            spans = unit["gold"]["gold_spans"]
            validate_quote_scope(spans, traces, sources)
            refs = {t["unit_id"]: t for t in traces}
            bindings = json.loads(
                (single.parent / "answer_points_with_bindings.json").read_bytes(),
                object_pairs_hook=_distinct,
            )
            if bindings["case_id"] != unit["unit_id"] or len(bindings["rows"]) != len(
                row["answer_point_bindings"]
            ):
                return ["D2_BINDING_MISMATCH"]
            for binding, local in zip(row["answer_point_bindings"], bindings["rows"], strict=True):
                _check_binding(unit["question"], binding, local, refs)
                bound = [refs[ref] for ref in binding["unit_ids"]]
                if not any(
                    s["doc_id"] == t["doc_id"]
                    and (s["span"] in t["text"] or t["text"] in s["span"])
                    for s in spans
                    for t in bound
                ):
                    return ["D2_POINT_QUOTE_MISSING"]
        return []
    except (OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError) as exc:
        # Do not leak validation payloads into the package log.
        msg = str(exc)
        return [msg if re.fullmatch(r"D2_[A-Z_]+(?::.*)?", msg) else "D2_PACKAGE_INVALID"]
