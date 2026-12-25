"""抽取指标：实体/关系 P/R/F1 与 schema 符合率、幻觉率。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import (
    Judgement,
    aggregate,
    aggregate_ratio,
    check_batch,
    digest_material,
    unavailable,
    use_judgement,
)

ENTITY_TYPES = frozenset(
    {
        "PERSON",
        "ORG",
        "ROLE",
        "POLICY",
        "PROCESS",
        "LIMIT",
        "DATE",
        "PERIOD",
        "AMOUNT",
        "PRODUCT",
        "SYSTEM",
        "LOCATION",
        "DOC_ID",
        "OTHER",
    }
)
RELATION_TYPES = frozenset(
    {
        "BELONGS_TO",
        "REPORTS_TO",
        "GOVERNS",
        "APPLIES_TO",
        "EFFECTIVE_FROM",
        "VALID_FOR",
        "REQUIRES",
        "REFERENCES",
        "HAS_VALUE",
        "OTHER_REL",
    }
)


@dataclass(frozen=True)
class Span:
    start: int
    end: int


@dataclass(frozen=True)
class Entity:
    name: str
    type: str
    span: Span | None = None


@dataclass(frozen=True)
class Relation:
    head: str
    tail: str
    type: str


@dataclass(frozen=True)
class ExtractionSample:
    case_id: str
    track: str
    source_text: str
    text_digest: str
    audit_text_digest: str
    schema_version: str
    audit_schema_version: str
    gold_entities: tuple[Entity, ...]
    entities: tuple[Entity, ...] | None
    gold_relations: tuple[Relation, ...] = ()
    relations: tuple[Relation, ...] | None = None
    semantic_judgements: dict[int, Judgement] = field(default_factory=dict)
    dataset_id: str = "QA-D6"
    semantic_judge_failed: bool = False


def normalize_name(text: str) -> str:
    # J-05 仅全半角、大小写和冗余空格，不做别名/同义词扩展。
    """按实体匹配规则规范化名称。

    Args: text
    Returns: str。
    Raises: 无额外业务异常。
    Example: normalize_name(text)
    """
    half = "".join(
        " " if c == "\u3000" else chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c
        for c in text.strip()
    )
    return re.sub(r"\s+", " ", half.lower()).strip()


def _valid_span(span: Span | None, length: int) -> bool:
    return (
        span is not None
        and type(span.start) is int
        and type(span.end) is int
        and 0 <= span.start < span.end <= length
    )


def extraction_material(s: ExtractionSample) -> str:
    """为当前抽取结果和来源材料建立摘要。

    Args: s
    Returns: str。
    Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
    Example: extraction_material(s)
    """
    return digest_material(
        s.case_id,
        s.text_digest,
        [
            (e.name, e.type, (e.span.start, e.span.end) if e.span else None)
            for e in s.entities or ()
        ],
        [(r.head, r.tail, r.type) for r in s.relations or ()],
    )


def _verify(s: ExtractionSample) -> None:
    actual = hashlib.sha256(s.source_text.encode("utf-8")).hexdigest()
    if actual != s.text_digest or s.audit_text_digest != actual:
        raise ValueError("源片段摘要与 audit 对账失败")
    if not s.schema_version or s.schema_version != s.audit_schema_version:
        raise ValueError("词表版本与抽取产物不一致")
    if s.schema_version != "1.0":
        raise ValueError("当前仅支持按评测集规范冻结的 1.0 词表，未知版本不得套用旧枚举")
    if s.entities is None:
        raise ValueError("缺 extraction 抽取产物（C-03）")
    if any(
        not e.name or e.type not in ENTITY_TYPES or not _valid_span(e.span, len(s.source_text))
        for e in s.gold_entities
    ):
        raise ValueError("金标准实体缺名称、合法类型或有效位置")
    if len(set(s.gold_entities)) != len(s.gold_entities):
        raise ValueError("金标准实体重复")
    names = {e.name for e in s.gold_entities}
    if any(
        r.type not in RELATION_TYPES or r.head not in names or r.tail not in names
        for r in s.gold_relations
    ):
        raise ValueError("金标准关系类型非法或端点悬空")


def _maximum_matching(edges: list[list[int]]) -> dict[int, int]:
    """增广路最大一对一匹配，避免重复抽取重复命中同一 gold。"""
    right_to_left: dict[int, int] = {}

    def visit(left: int, seen: set[int]) -> bool:
        for right in edges[left]:
            if right in seen:
                continue
            seen.add(right)
            if right not in right_to_left or visit(right_to_left[right], seen):
                right_to_left[right] = left
                return True
        return False

    for left in range(len(edges)):
        visit(left, set())
    return {left: right for right, left in right_to_left.items()}


def match_entities(s: ExtractionSample) -> dict[int, int]:
    """按类型、名称和位置求一对一匹配，返回预测与金标实体索引映射。

    Args: s
    Returns: dict[int, int]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: match_entities(s)
    """
    _verify(s)
    edges: list[list[int]] = []
    for e in s.entities or ():
        candidates: list[tuple[int, int]] = []
        for index, g in enumerate(s.gold_entities):
            if (
                e.type not in ENTITY_TYPES
                or e.type != g.type
                or normalize_name(e.name) != normalize_name(g.name)
            ):
                continue
            if e.span is None:
                candidates.append((3, index))
            elif _valid_span(e.span, len(s.source_text)) and g.span is not None:
                overlap = max(0, min(e.span.end, g.span.end) - max(e.span.start, g.span.start))
                union = max(e.span.end, g.span.end) - min(e.span.start, g.span.start)
                if e.span == g.span:
                    candidates.append((1, index))
                elif overlap / union >= 0.5:
                    candidates.append((2, index))
        edges.append([index for _, index in sorted(candidates)])
    return _maximum_matching(edges)


def _ratio_result(code: str, rows: list[dict[str, Any]], min_samples: int | None) -> MetricResult:
    return aggregate_ratio(code, rows, min_samples=min_samples)


def compute_extraction_quality(
    samples: list[ExtractionSample],
    *,
    min_samples: int | None = 50,
) -> dict[str, MetricResult]:
    """实体 P/R/F1、实体与关系 schema 比例；关系 P/R/F1 另列。

    甲方交开发侧设计的整批门槛采用可配置50题；单题实体不足10的资格另行检查。

    Args: samples, min_samples
    Returns: dict[str, MetricResult]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_extraction_quality(samples, min_samples=min_samples)
    """
    check_batch(samples, {"QA-D6"})
    codes = (
        "extraction_precision",
        "extraction_recall",
        "extraction_f1",
        "entity_schema_rate",
        "relation_schema_rate",
        "relation_precision",
        "relation_recall",
        "relation_f1",
    )
    groups: dict[str, list[dict[str, Any]]] = {c: [] for c in codes}
    for s in samples:
        rows: dict[str, dict[str, Any]] = {c: {"case_id": s.case_id, "value": None} for c in codes}
        try:
            matches = match_entities(s)
            entities = s.entities or ()
            n, g, hits = len(entities), len(s.gold_entities), len(matches)
            approximate = any(e.span is None for e in entities)
            for row in rows.values():
                row.update(approximate_name_only=approximate, extracted_count=n, gold_count=g)
            if n and g:
                p, r = hits / n, hits / g
                rows["extraction_precision"]["value"] = p
                rows["extraction_recall"]["value"] = r
                if n >= 10:
                    rows["extraction_f1"]["value"] = 2 * p * r / (p + r) if p + r else 0.0
                else:
                    rows["extraction_f1"]["na_reason"] = "抽取实体数不足 10，不计入 F1 宏平均"
            elif g and n == 0:
                rows["extraction_recall"]["value"] = 0.0
            if n:
                other = sum(e.type == "OTHER" for e in entities) / n
                conforming = sum(
                    bool(e.name)
                    and e.type in ENTITY_TYPES
                    and _valid_span(e.span, len(s.source_text))
                    for e in entities
                )
                rows["entity_schema_rate"].update(
                    value=(conforming if other <= 0.3 else 0) / n,
                    numerator=conforming if other <= 0.3 else 0,
                    denominator=n,
                    other_share=other,
                )
            if s.relations is not None and s.relations:
                rels = s.relations
                other_rel = sum(r.type == "OTHER_REL" for r in rels) / len(rels)
                conforming_rel = sum(
                    bool(r.head and r.tail) and r.type in RELATION_TYPES for r in rels
                )
                rows["relation_schema_rate"].update(
                    value=(conforming_rel if other_rel <= 0.3 else 0) / len(rels),
                    numerator=conforming_rel if other_rel <= 0.3 else 0,
                    denominator=len(rels),
                    other_share=other_rel,
                )
            if s.relations is not None and s.gold_relations:
                matched_names: dict[str, set[str]] = {}
                for pred, gold in matches.items():
                    matched_names.setdefault(normalize_name(entities[pred].name), set()).add(
                        s.gold_entities[gold].name
                    )
                edges = [
                    [
                        i
                        for i, gold_rel in enumerate(s.gold_relations)
                        if rel.type in RELATION_TYPES
                        and rel.type == gold_rel.type
                        and gold_rel.head in matched_names.get(normalize_name(rel.head), set())
                        and gold_rel.tail in matched_names.get(normalize_name(rel.tail), set())
                    ]
                    for rel in s.relations
                ]
                rh = len(_maximum_matching(edges))
                rp = rh / len(s.relations) if s.relations else 0.0
                rr = rh / len(s.gold_relations)
                if s.relations:
                    rows["relation_precision"]["value"] = rp
                rows["relation_recall"]["value"] = rr
                if n >= 10:
                    rows["relation_f1"]["value"] = 2 * rp * rr / (rp + rr) if rp + rr else 0.0
        except ValueError as exc:
            for row in rows.values():
                row["na_reason"] = str(exc)
        for code, row in rows.items():
            if row["value"] is None:
                row.setdefault("na_reason", "缺抽取结构、金标准或分母为零")
            groups[code].append(row)
    results: dict[str, MetricResult] = {}
    for code, batch_rows in groups.items():
        metric_result = (
            _ratio_result(code, batch_rows, min_samples)
            if "schema_rate" in code
            else aggregate(code, batch_rows, min_samples=min_samples)
        )
        assert metric_result.detail is not None
        metric_result.detail["sample_policy"] = "extraction-minimum-v1"
        metric_result.detail["aggregation"] = (
            "pooled_ratio_cluster_bootstrap" if "schema_rate" in code else "case_macro_average"
        )
        results[code] = metric_result
    return results


def extraction_grounding_stage(sample: ExtractionSample, entity: Entity) -> str:
    """判断该实体是否有来源文本支持或需要语义复核。

    Args: sample, entity
    Returns: str。
    Raises: 无额外业务异常。
    Example: extraction_grounding_stage(sample, entity)
    """
    span = entity.span
    if not _valid_span(span, len(sample.source_text)):
        return "position"
    assert span is not None
    source = normalize_name(sample.source_text[span.start : span.end])
    name = normalize_name(entity.name)
    if source != name:
        # Explicitly recognized same-month date range, including a shortened endpoint.
        month = re.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月", name)
        dates = re.fullmatch(
            r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*至\s*"
            r"(?:(\d{4})\s*年\s*)?(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*日",
            source,
        )
        if month and dates:
            year, number, day, end_year, end_month, end_day = dates.groups()
            try:
                start = date(int(year), int(number), int(day))
                end = date(int(end_year or year), int(end_month or number), int(end_day))
            except ValueError:
                return "name"
            if (start.year, start.month) == (end.year, end.month) == tuple(
                map(int, month.groups())
            ) and start <= end:
                return "supported"
        return "name"
    return "semantic" if sample.relations != () else "supported"


def compute_extraction_hallucination(
    samples: list[ExtractionSample],
    *,
    min_samples: int | None = 50,
) -> MetricResult:
    """按来源支持情况汇总抽取幻觉率。

    Args: samples, min_samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_extraction_hallucination(samples, min_samples=min_samples)
    """
    check_batch(samples, {"QA-D6"})
    code = "extraction_hallucination"
    if any(s.entities is None or any(e.span is None for e in s.entities) for s in samples):
        return unavailable(code, "缺抽取产物或 span，整项不可测")
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            _verify(s)
            entities = s.entities or ()
            if not entities:
                raise ValueError("没有抽取实体，分母为零")
            unsupported = 0
            row["judge_entity_count"] = 0
            for index, entity in enumerate(entities):
                stage = extraction_grounding_stage(s, entity)
                if stage in {"position", "name"}:
                    unsupported += 1
                elif stage == "semantic":
                    if s.semantic_judge_failed:
                        raise ValueError("抽取语义裁判调用失败，该题不计分")
                    label = use_judgement(
                        s.semantic_judgements.get(index),
                        extraction_material(s),
                        {"supported", "unsupported", "reasonable_generalization"},
                        row,
                    )
                    row["judge_entity_count"] += 1
                    unsupported += label == "unsupported"
            row.update(
                value=unsupported / len(entities), numerator=unsupported, denominator=len(entities)
            )
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    result = _ratio_result(code, rows, min_samples)
    assert result.detail is not None
    result.detail["sample_policy"] = "extraction-minimum-v1"
    result.detail["small_entity_count_scope"] = "pooled_valid_entities"
    valid = [row for row in rows if row["value"] is not None]
    total_entities = sum(row["denominator"] for row in valid)
    judged = sum(row["judge_entity_count"] for row in valid)
    result.detail["judge_participation"] = judged > 0
    share = judged / total_entities if total_entities else None
    result.detail["judge_entity_share"] = share
    result.detail["comparable_to_deterministic"] = share is not None and share <= 0.5
    result.detail["prompt_versions"] = sorted(
        {
            stamp["prompt_version"]
            for row in valid
            for stamp in row.get("judgements", [])
            if stamp["prompt_version"]
        }
    )
    if result.detail.get("denominator", 0) < 10:
        result.ci_low = result.ci_high = None
        result.detail["ci_method"] = None
    return result
