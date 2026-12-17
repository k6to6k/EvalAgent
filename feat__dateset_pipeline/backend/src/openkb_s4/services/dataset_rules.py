"""Additional dataset gates for frozen S5 snapshots."""
from collections import Counter
from typing import Any

from ..domain.contracts import canonical_sha256
from ..domain.v13 import grade_map


def schema_diagnostics(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    report = []
    for unit in units:
        if unit["dataset"] != "QA-D6":
            continue
        gold = unit["gold"]
        ratios = {}
        for key, other in (("gold_entities", "OTHER"), ("gold_relations", "OTHER_REL")):
            items = gold.get(key, [])
            ratios[other] = sum(item["type"] == other for item in items) / len(items) if items else None
        report.append({"unit_id": unit["unit_id"], "ratios": ratios,
                       "over_limit": any(v is not None and v > 0.3 for v in ratios.values())})
    return report


def retrieval_depth(unit: dict[str, Any]) -> int | None:
    if unit["dataset"] in {"QA-D1", "QA-D2"}:
        return 5
    if unit["dataset"] == "QA-D3":
        return 10 if len(unit.get("reasoning_chain", [])) == 2 else 20
    return None


def qa_checks(unit: dict[str, Any], problems: list[str]) -> None:
    uid, dataset, gold = unit["unit_id"], unit["dataset"], unit.get("gold") or {}
    k = retrieval_depth(unit)
    if k and unit.get("evaluation_k", k) != k:
        problems.append(f"{uid} 应使用 K={k}。")
    if dataset == "QA-D3":
        hops = unit.get("reasoning_chain", [])
        ids = gold.get("gold_doc_ids", [])
        if len(hops) != len(ids) or any(isinstance(h, dict) and h.get("doc_id", doc) != doc
                                        for h, doc in zip(hops, ids, strict=False)):
            problems.append(f"{uid} 推理跳数或证据顺序与金标准文档不符。")
    if dataset == "QA-D5":
        facts = {str(f).strip() for f in unit.get("key_facts", [])}
        citations = {c["fact"].strip() for c in gold.get("required_citations", [])}
        if "" in facts or len(facts) != len(unit.get("key_facts", [])) or not citations <= facts:
            problems.append(f"{uid} 关键事实必须唯一，必需引用应对应已列出的事实。")


def lineage(units: list[dict[str, Any]], packages: list[dict[str, Any]], problems: list[str]) -> dict[str, Any]:
    """Resolve D7 against signed releases, not just the supplied copies of source gold."""
    derived = [u for u in units if u["dataset"] == "QA-D7"]
    if not derived:
        return {}
    sources: dict[str, list[tuple[dict[str, Any], dict[str, Any], str]]] = {}
    for package in packages:
        version = package["manifest.json"]["version"]
        for q, g, p in zip(package["questions.jsonl"], package["gold.jsonl"], package["provenance.jsonl"], strict=True):
            if q["dataset"] not in {"QA-D1", "QA-D2", "QA-D3"}:
                continue
            for identity in {q["unit_id"], p["source_unit_id"]}:
                source = {**q, "reasoning_chain": g.get("reasoning_chain", [])}
                sources.setdefault(identity, []).append((source, g["gold"], version))
    counts = Counter(str(u.get("primary_source_dataset")) for u in derived)
    versions: dict[str, str] = {}
    for u in derived:
        uid = u["unit_id"]
        expected: dict[str, int] = {}
        spans: set[str] = set()
        copied = {r.get("unit_id"): r for r in u.get("resolved_sources", [])}
        for identity in u.get("source_case_ids", []):
            matches = sources.get(identity, [])
            if len(matches) != 1:
                problems.append(f"{uid} 源题 {identity} 未入库或编号不唯一，请使用正式题号。")
                continue
            q, gold, version = matches[0]
            ds = q["dataset"]
            ref = copied.get(identity, {})
            if (ref.get("dataset") != ds or ref.get("version", version) != version
                    or ref.get("evaluation_k") != q.get("evaluation_k", retrieval_depth(q))
                    or versions.setdefault(ds, version) != version):
                problems.append(f"{uid} 源题 {identity} 的题型、版本或 K 不符。")
            grades = grade_map(gold.get("relevance_grades"))
            if grades != grade_map((ref.get("gold") or {}).get("relevance_grades")):
                problems.append(f"{uid} 源题 {identity} 的等级与冻结金标不符。")
            for doc, grade in grades.items():
                expected[doc] = max(grade, expected.get(doc, 0))
            spans.update(canonical_sha256(span) for span in gold.get("gold_spans", []))
        actual = u.get("gold") or {}
        if (grade_map(actual.get("relevance_grades")) != expected
                or {canonical_sha256(s) for s in actual.get("gold_spans", [])} != spans):
            problems.append(f"{uid} 派生题文档、等级或证据片段与来源不符。")
    return {"source_dataset_versions": versions, "source_dataset_counts": dict(counts),
            "source_dataset_mix": {k: v / len(derived) for k, v in counts.items()}}
