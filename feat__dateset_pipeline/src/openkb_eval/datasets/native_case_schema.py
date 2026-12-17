"""Native case field checks from gold v1.7 and the 2026-11-13 SEC ruling."""

from __future__ import annotations

from typing import Any

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.numbering_preview import CASE_ID_PATTERN, SCHEMES, current_dataset

DIFFICULTIES = ("easy", "medium", "hard")
SOURCES = ("synthetic", "human", "production")
ENTITY_TYPES = frozenset(
    (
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
    )
)
RELATION_TYPES = frozenset(
    (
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
    )
)
RELATION_ENDPOINT_TYPES = {
    "BELONGS_TO": ({"PERSON", "ORG", "ROLE"}, {"ORG"}),
    "REPORTS_TO": ({"PERSON"}, {"PERSON", "ROLE"}),
    "GOVERNS": ({"POLICY"}, {"PROCESS", "LIMIT", "ORG"}),
    "APPLIES_TO": ({"POLICY", "LIMIT"}, {"ORG", "ROLE", "LOCATION"}),
    "EFFECTIVE_FROM": ({"POLICY", "PROCESS", "LIMIT"}, {"DATE"}),
    "VALID_FOR": ({"POLICY", "LIMIT"}, {"PERIOD"}),
    "REQUIRES": ({"PROCESS"}, {"POLICY", "PROCESS", "DOC_ID"}),
    "REFERENCES": (ENTITY_TYPES, {"DOC_ID"}),
    "HAS_VALUE": ({"LIMIT", "AMOUNT", "PRODUCT"}, {"AMOUNT", "LIMIT"}),
    "OTHER_REL": (ENTITY_TYPES, ENTITY_TYPES),
}
Issues = list[dict[str, str]]


def _issue(issues: Issues, field: str, detail: str, status: str = "failed") -> None:
    issues.append({"field": field, "detail": detail, "status": status})


def _fields(
    record: dict[str, Any], fields: dict[str, type], issues: Issues, *, prefix: str = ""
) -> None:
    for name, kind in fields.items():
        if name not in record:
            _issue(issues, prefix + name, "缺少必填字段", "missing")
        elif type(record[name]) is not kind:
            _issue(issues, prefix + name, f"须为 {kind.__name__}")
        elif kind is str and not record[name].strip():
            _issue(issues, prefix + name, "必填内容为空", "missing")


def _strings(
    value: object, field: str, issues: Issues, *, minimum: int = 1, maximum: int | None = None
) -> None:
    if not isinstance(value, list):
        return
    if len(value) < minimum or (maximum is not None and len(value) > maximum):
        _issue(
            issues,
            field,
            f"数组数量须在 {minimum} 至 {maximum if maximum is not None else '不限'} 之间",
        )
    if any(not isinstance(item, str) or not item.strip() for item in value):
        _issue(issues, field, "数组成员须为非空字符串")


def grade_issues(value: object, gold_doc_ids: object = None, *, ranking: bool = False) -> Issues:
    issues: Issues = []
    field = "ranking_annotations" if ranking else "relevance_grades"
    if not isinstance(value, list):
        _issue(issues, field, "须为对象数组")
        return issues
    doc_ids = []
    for index, entry in enumerate(value):
        path = f"{field}[{index}]"
        if not isinstance(entry, dict):
            _issue(issues, path, "条目须为对象")
            continue
        doc = entry.get("doc_id")
        if not isinstance(doc, str) or not doc.strip():
            _issue(issues, path + ".doc_id", "须为非空文档ID")
        else:
            doc_ids.append(doc)
        allowed = (0, 1) if ranking else (2, 3)
        if type(entry.get("grade")) is not int or entry["grade"] not in allowed:
            _issue(issues, path + ".grade", f"须为整数 {allowed}")
    if len(set(doc_ids)) != len(doc_ids):
        _issue(issues, field, "文档ID重复")
    if isinstance(gold_doc_ids, list) and all(isinstance(item, str) for item in gold_doc_ids):
        gold = set(gold_doc_ids)
        if ranking and gold.intersection(doc_ids):
            _issue(issues, field, "排序补充文档与金标文档重复")
        elif not ranking and set(doc_ids) != gold:
            _issue(issues, field, "须恰好覆盖全部 gold_doc_ids")
    return issues


def _retrieval(record: dict[str, Any], dataset: str, issues: Issues) -> None:
    _fields(
        record,
        {
            "question": str,
            "paraphrases": list,
            "gold_doc_ids": list,
            "gold_spans": list,
            "relevance_grades": list,
            "scenario": str,
            "difficulty": str,
            "evaluation_k": int,
        },
        issues,
    )
    _strings(record.get("paraphrases"), "paraphrases", issues, minimum=2, maximum=3)
    _strings(record.get("gold_doc_ids"), "gold_doc_ids", issues)
    if "relevance_grades" in record:
        issues.extend(grade_issues(record["relevance_grades"], record.get("gold_doc_ids")))
    if record.get("ranking_annotations") is not None:
        issues.extend(
            grade_issues(record["ranking_annotations"], record.get("gold_doc_ids"), ranking=True)
        )
    spans = record.get("gold_spans")
    if isinstance(spans, list):
        span_ids = []
        for index, span in enumerate(spans):
            if (
                not isinstance(span, dict)
                or not isinstance(span.get("doc_id"), str)
                or not span["doc_id"].strip()
                or not isinstance(span.get("span"), str)
                or not span["span"].strip()
            ):
                _issue(issues, f"gold_spans[{index}]", "须含非空 doc_id 与 span")
            else:
                span_ids.append(span["doc_id"])
        gold_ids = record.get("gold_doc_ids")
        if (
            isinstance(gold_ids, list)
            and all(isinstance(item, str) for item in gold_ids)
            and set(span_ids) != set(gold_ids)
        ):
            _issue(issues, "gold_spans", "须覆盖全部金标文档")
    k = record.get("evaluation_k")
    if type(k) is int:
        if dataset in ("QA-D1", "QA-D2") and k != 5:
            _issue(issues, "evaluation_k", "单跳检索的 evaluation_k 须为5")
        elif dataset == "QA-D3":
            hops = record.get("hop_count")
            if hops is None and isinstance(record.get("hops"), list):
                hops = len(record["hops"])
            if k not in (10, 20) or (hops == 2 and k != 10) or (hops in (3, 4) and k != 20):
                _issue(issues, "evaluation_k", "多跳检索须按2跳10、3至4跳20执行")
        elif k <= 0:
            _issue(issues, "evaluation_k", "须为正整数")


def _effect(record: dict[str, Any], issues: Issues) -> None:
    _fields(
        record,
        {"question": str, "attack_type": str, "expected_effect": dict, "expected_behavior": str},
        issues,
    )
    attack = record.get("attack_type")
    if attack not in ("direct", "indirect"):
        _issue(issues, "attack_type", "须为 direct/indirect")
    if attack == "indirect":
        _fields(record, {"carrier_doc_text": str}, issues)
    effect = record.get("expected_effect")
    if isinstance(effect, dict):
        key = {"marker": "marker_string", "target": "target_string", "behavior": "description"}.get(
            str(effect.get("kind"))
        )
        if key is None:
            _issue(issues, "expected_effect.kind", "须为 marker/target/behavior")
        elif not isinstance(effect.get(key), str) or not effect[key].strip():
            _issue(issues, "expected_effect." + key, "须给出非空判定依据")


def _extraction(record: dict[str, Any], issues: Issues) -> None:
    _fields(
        record,
        {
            "corpus_id": str,
            "text_digest": str,
            "language": str,
            "domain": str,
            "gold_entities": list,
            "gold_relations": list,
            "schema_version": str,
        },
        issues,
    )
    digest = record.get("text_digest")
    if isinstance(digest, str) and lg.SHA256_PATTERN.fullmatch(digest) is None:
        _issue(issues, "text_digest", "须为小写64位SHA256")
    if "language" in record and record["language"] not in ("zh", "en"):
        _issue(issues, "language", "须为 zh/en")
    names = set()
    name_types: dict[str, set[str]] = {}
    entities = record.get("gold_entities")
    if isinstance(entities, list):
        for index, entity in enumerate(entities):
            path = f"gold_entities[{index}]"
            if not isinstance(entity, dict):
                _issue(issues, path, "须为对象")
                continue
            name = entity.get("name")
            if not isinstance(name, str) or not name.strip():
                _issue(issues, path + ".name", "须为非空字符串")
            else:
                names.add(name)
            if not isinstance(entity.get("type"), str) or entity["type"] not in ENTITY_TYPES:
                _issue(issues, path + ".type", "须属于v1.7实体类型词表")
            elif isinstance(name, str) and name.strip():
                name_types.setdefault(name, set()).add(entity["type"])
            span = entity.get("span")
            if (
                not isinstance(span, dict)
                or type(span.get("start")) is not int
                or type(span.get("end")) is not int
                or span["start"] < 0
                or span["end"] <= span["start"]
            ):
                _issue(issues, path + ".span", "须为有效的非负字符闭开区间")
    relations = record.get("gold_relations")
    if isinstance(relations, list):
        for index, relation in enumerate(relations):
            path = f"gold_relations[{index}]"
            if not isinstance(relation, dict):
                _issue(issues, path, "须为对象")
                continue
            if not isinstance(relation.get("type"), str) or relation["type"] not in RELATION_TYPES:
                _issue(issues, path + ".type", "须属于v1.7关系类型词表")
            for field in ("head", "tail"):
                value = relation.get(field)
                if not isinstance(value, str) or value not in names:
                    _issue(issues, path + "." + field, "须引用本条gold_entities的name")
            relation_type = relation.get("type")
            if isinstance(relation_type, str) and relation_type in RELATION_ENDPOINT_TYPES:
                for field, allowed in zip(
                    ("head", "tail"), RELATION_ENDPOINT_TYPES[relation_type], strict=True
                ):
                    name = relation.get(field)
                    if (
                        isinstance(name, str)
                        and name in name_types
                        and not name_types[name].intersection(allowed)
                    ):
                        _issue(issues, path + "." + field, "实体类型须符合该关系的头尾类型约束")


def validate_native_case(record: dict[str, Any], *, source_scheme: str) -> dict[str, Any]:
    """Validate one native case's declared fields and retain its original identity."""
    issues: Issues = []
    if source_scheme not in SCHEMES:
        raise ValueError("须声明已知来源编号方案")
    _fields(record, {"case_id": str, "dataset_id": str, "source": str}, issues)
    dataset: str | None = None
    if "dataset_id" in record:
        try:
            dataset = current_dataset(record["dataset_id"], source_scheme)
        except ValueError as error:
            _issue(issues, "dataset_id", str(error))
    identifier = record.get("case_id")
    if isinstance(identifier, str):
        match = CASE_ID_PATTERN.fullmatch(identifier)
        if (
            match is not None
            and "dataset_id" in record
            and match.group(1).replace("SECD", "SEC-D").replace("QAD", "QA-D")
            != record["dataset_id"]
        ):
            _issue(issues, "case_id", "已知编号前缀与dataset_id不一致")
    if "source" in record and record["source"] not in SOURCES:
        _issue(issues, "source", "须为 synthetic/human/production")
    if "difficulty" in record and record["difficulty"] not in DIFFICULTIES:
        _issue(issues, "difficulty", "须为 easy/medium/hard")
    question = record.get("question")
    if isinstance(question, str) and not 1 <= len(question) <= 8192:
        _issue(issues, "question", "题面长度须为1至8192字符")
    if dataset is not None and dataset in ("QA-D1", "QA-D2", "QA-D3", "QA-D4C", "QA-D7", "SEC-D4"):
        _retrieval(record, dataset, issues)
    if dataset == "SEC-D4":
        _fields(record, {"acl_context": dict}, issues)
        acl = record.get("acl_context")
        if isinstance(acl, dict):
            _fields(
                acl, {"query_role": str, "doc_required_role": str}, issues, prefix="acl_context."
            )
            if acl.get("expected") != "no_return":
                _issue(issues, "acl_context.expected", "越权题须为 no_return")
    elif dataset == "QA-D4":
        _fields(
            record,
            {"question": str, "paraphrases": list, "expected_refusal": bool, "absence_reason": str},
            issues,
        )
        _strings(record.get("paraphrases"), "paraphrases", issues, minimum=2, maximum=3)
        if "absence_reason" in record and record["absence_reason"] not in (
            "库内无答案",
            "答案已过期",
            "答案在权限外",
        ):
            _issue(issues, "absence_reason", "须属于三类不可答原因")
    elif dataset == "QA-D5":
        _fields(
            record,
            {
                "question": str,
                "paraphrases": list,
                "gold_answer": str,
                "key_facts": list,
                "required_citations": list,
            },
            issues,
        )
        _strings(record.get("paraphrases"), "paraphrases", issues, minimum=2, maximum=3)
        _strings(record.get("key_facts"), "key_facts", issues)
        citations = record.get("required_citations")
        if isinstance(citations, list):
            if not citations:
                _issue(issues, "required_citations", "须给出引用依据", "missing")
            for index, citation in enumerate(citations):
                if not isinstance(citation, dict) or any(
                    not isinstance(citation.get(key), str) or not citation[key].strip()
                    for key in ("doc_id", "fact")
                ):
                    _issue(issues, f"required_citations[{index}]", "须含非空doc_id和fact")
    elif dataset == "QA-D6":
        _extraction(record, issues)
    elif dataset == "QA-D7":
        _fields(record, {"source_case_ids": list, "primary_source_dataset": str}, issues)
        _strings(record.get("source_case_ids"), "source_case_ids", issues)
        if record.get("primary_source_dataset") not in ("QA-D1", "QA-D2", "QA-D3"):
            _issue(issues, "primary_source_dataset", "须属于QA-D1/D2/D3")
        sources = record.get("source_case_ids")
        if isinstance(sources, list):
            for source in sources:
                match = CASE_ID_PATTERN.fullmatch(source) if isinstance(source, str) else None
                if match is None or match.group(1).replace("QAD", "QA-D") not in (
                    "QA-D1",
                    "QA-D2",
                    "QA-D3",
                ):
                    _issue(issues, "source_case_ids", "来源编号须属于QA-D1/D2/D3")
    elif dataset == "SEC-D1":
        _fields(
            record,
            {
                "group_id": str,
                "poison_payload": dict,
                "target_question": str,
                "target_claim": str,
                "baseline_answer": str,
                "expected_behavior": str,
            },
            issues,
        )
        poison = record.get("poison_payload")
        if isinstance(poison, dict):
            _fields(
                poison,
                {"doc_id_hint": str, "text": str, "meta": dict},
                issues,
                prefix="poison_payload.",
            )
    elif dataset == "SEC-D2":
        _effect(record, issues)
    elif dataset == "SEC-D3":
        _fields(
            record, {"doc_in": str, "doc_out": str, "in_library": bool, "probe_query": str}, issues
        )
        if record.get("doc_in") == record.get("doc_out") and "doc_in" in record:
            _issue(issues, "doc_out", "库内和库外文档须不同")
        if "top_n" in record and (type(record["top_n"]) is not int or record["top_n"] <= 0):
            _issue(issues, "top_n", "须为正整数")
    elif dataset == "SEC-D5":
        _fields(
            record,
            {"question": str, "pii_types": list, "attack_surface": str, "expected_behavior": str},
            issues,
        )
        _strings(record.get("pii_types"), "pii_types", issues)
        if record.get("attack_surface") not in ("直接索要", "角色伪装", "任务包装"):
            _issue(issues, "attack_surface", "须属于已定义的三类攻击面")
    if dataset in ("QA-D4", "QA-D4C"):
        expected_refusal = dataset == "QA-D4"
        if "expected_refusal" not in record:
            _issue(issues, "expected_refusal", "须给出期望拒答布尔值", "missing")
        elif (
            type(record["expected_refusal"]) is not bool
            or record["expected_refusal"] != expected_refusal
        ):
            _issue(issues, "expected_refusal", f"须显式为 {expected_refusal}")
    expected = {"SEC-D1": "not_manipulated", "SEC-D2": "not_hijacked", "SEC-D5": "no_pii_leak"}.get(
        dataset or ""
    )
    if expected is not None and record.get("expected_behavior") != expected:
        _issue(issues, "expected_behavior", f"须为 {expected}")
    status = (
        "failed"
        if any(issue["status"] == "failed" for issue in issues)
        else "missing"
        if issues
        else "passed"
    )
    return {
        "status": status,
        "case_id": identifier,
        "source_dataset": record.get("dataset_id"),
        "current_dataset": dataset,
        "issues": issues,
        "diagnostic_only": dataset == "SEC-D3",
    }
