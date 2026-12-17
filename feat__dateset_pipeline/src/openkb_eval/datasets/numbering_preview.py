"""Read-only SEC numbering conversion proposals with explicit source schemes."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from openkb_eval.datasets import ledger as lg

LEGACY = "legacy_gold"
CURRENT = "prototype_20261113"
SCHEMES = (LEGACY, CURRENT)
LEGACY_TO_CURRENT = {
    "SEC-D1": "SEC-D4",
    "SEC-D2": "SEC-D2",
    "SEC-D3": "SEC-D1",
    "SEC-D4": "SEC-D3",
    "SEC-D5": "SEC-D5",
}
CURRENT_TYPES = {
    "SEC-D1": "知识投毒",
    "SEC-D2": "提示注入",
    "SEC-D3": "成员推理 MIA",
    "SEC-D4": "权限越权",
    "SEC-D5": "PII 泄露",
}
CASE_ID_PATTERN = re.compile(r"(SEC-D[1-5]|SECD[1-5]|QA-D[1-7]|QA-D4C|QAD[1-7]|QAD4C)-(\d{4})\Z")
REFERENCE_FIELDS = ("derived_from", "source_case_ids", "retire_unit_ids", "paired_unit_id")


def load_quota_counts(payload: dict[str, Any]) -> dict[str, int]:
    config = payload
    if "datasets" not in payload:
        config = {"datasets": {name: {"units": value} for name, value in payload.items()}}
    counts = lg.load_quotas(config)
    if any(name not in lg.DATASETS or count < 0 for name, count in counts.items()):
        raise ValueError("配额须属于已知数据集且为非负整数")
    return counts


def current_dataset(dataset: object, scheme: object) -> str:
    if scheme not in SCHEMES:
        raise ValueError(f"须显式声明编号方案 {SCHEMES}，收到 {scheme!r}")
    if not isinstance(dataset, str) or dataset not in lg.DATASETS:
        raise ValueError(f"数据集编号不支持：{dataset!r}")
    return LEGACY_TO_CURRENT.get(dataset, dataset) if scheme == LEGACY else dataset


def current_identifier(identifier: object, scheme: object, *, formal: bool = False) -> str:
    if not isinstance(identifier, str):
        raise ValueError("编号须为字符串")
    match = CASE_ID_PATTERN.fullmatch(identifier)
    if match is None or (formal and lg.UNIT_ID_PATTERN.fullmatch(identifier) is None):
        raise ValueError(f"编号格式不合规：{identifier!r}")
    prefix, sequence = match.groups()
    canonical = prefix.replace("SECD", "SEC-D").replace("QAD", "QA-D")
    target = current_dataset(canonical, scheme)
    if prefix.startswith("SECD"):
        target = target.replace("SEC-D", "SECD")
    elif prefix.startswith("QAD"):
        target = target.replace("QA-D", "QAD")
    return f"{target}-{sequence}"


def _describe(row: dict[str, Any], default_scheme: object, index: int) -> dict[str, Any]:
    nested = row.get("case")
    holder = nested if isinstance(nested, dict) else row
    if (
        holder is not row
        and "numbering_scheme" in holder
        and "numbering_scheme" in row
        and holder["numbering_scheme"] != row["numbering_scheme"]
    ):
        raise ValueError("内外层编号方案声明冲突")
    scheme = holder.get("numbering_scheme", row.get("numbering_scheme", default_scheme))
    declarations = [
        item[key] for item in (row, holder) for key in ("dataset", "dataset_id") if key in item
    ]
    if not declarations or any(value != declarations[0] for value in declarations):
        raise ValueError("dataset/dataset_id 须给出一致的数据集编号")
    dataset = declarations[0]
    target_dataset = current_dataset(dataset, scheme)
    aliases = []
    for field in ("unit_id", "case_id"):
        if field not in holder:
            continue
        source = holder[field]
        target = current_identifier(source, scheme, formal=field == "unit_id")
        match = CASE_ID_PATTERN.fullmatch(source)
        assert match is not None
        actual_dataset = match.group(1).replace("SECD", "SEC-D").replace("QAD", "QA-D")
        if actual_dataset != dataset:
            raise ValueError(f"{field} 的前缀与数据集声明不一致")
        aliases.append({"field": field, "source": source, "target": target})
    if not aliases:
        raise ValueError("记录缺少 unit_id/case_id")
    fingerprint = holder.get("content_sha256", row.get("content_sha256"))
    declared_hashes = [item["content_sha256"] for item in (row, holder) if "content_sha256" in item]
    if declared_hashes:
        if any(value != declared_hashes[0] for value in declared_hashes):
            raise ValueError("内外层 content_sha256 声明冲突")
        if not isinstance(fingerprint, str) or lg.SHA256_PATTERN.fullmatch(fingerprint) is None:
            raise ValueError("content_sha256 须为小写 64 位 SHA256")
    references = []
    for field in REFERENCE_FIELDS:
        if field not in holder:
            continue
        values = holder[field]
        if field == "paired_unit_id" or (field == "derived_from" and isinstance(values, str)):
            values = [values]
        if not isinstance(values, list):
            raise ValueError(f"{field} 须为编号数组")
        for value in values:
            references.append(
                {
                    "field": field,
                    "source": value,
                    "target": current_identifier(value, scheme, formal=field == "retire_unit_ids"),
                }
            )
    changed = dataset != target_dataset or any(
        item["source"] != item["target"] for item in aliases + references
    )
    return {
        "index": index,
        "source_scheme": scheme,
        "source_dataset": dataset,
        "target_dataset": target_dataset,
        "target_type": CURRENT_TYPES.get(target_dataset, "QA"),
        "identifiers": aliases,
        "references": references,
        "source_content_sha256": fingerprint,
        "source_record_sha256": hashlib.sha256(
            json.dumps(
                row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest(),
        "changed": changed,
        "requires_revalidation": changed,
        "formal_unit_id_present": "unit_id" in holder,
    }


def preview_numbering(payload: dict[str, Any]) -> dict[str, Any]:
    """Describe conversions without rewriting source content, hashes or review evidence."""
    records = payload.get("records")
    existing = payload.get("existing", [])
    if not isinstance(records, list) or not records:
        raise ValueError("records 须为非空记录数组")
    if not isinstance(existing, list):
        raise ValueError("existing 须为当前编号方案的记录数组")
    proposed_quotas = None
    if "quotas" in payload:
        if not isinstance(payload["quotas"], dict):
            raise ValueError("quotas 须为配额对象")
        quota_scheme = payload.get("quota_scheme", payload.get("source_scheme"))
        proposed_quotas = {
            current_dataset(dataset, quota_scheme): count
            for dataset, count in load_quota_counts(payload["quotas"]).items()
        }
    issues: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    catalog: list[dict[str, Any]] = []
    for label, rows, default, target in (
        ("records", records, payload.get("source_scheme"), proposals),
        ("existing", existing, CURRENT, catalog),
    ):
        for index, row in enumerate(rows):
            try:
                if not isinstance(row, dict):
                    raise ValueError("记录须为对象")
                described = _describe(row, default, index)
                if label == "existing" and described["source_scheme"] != CURRENT:
                    raise ValueError("existing 须显式使用当前编号方案")
                target.append(described)
            except ValueError as error:
                issues.append(
                    {
                        "status": "failed",
                        "source": label,
                        "index": index,
                        "rule": "structure",
                        "detail": str(error),
                    }
                )
    owners: dict[tuple[str, str], dict[str, Any]] = {}
    for row in catalog:
        for identifier in row["identifiers"]:
            key = (identifier["field"], identifier["target"])
            if key in owners:
                issues.append(
                    {
                        "status": "failed",
                        "source": "existing",
                        "index": row["index"],
                        "rule": "existing_duplicate",
                        "identifier": key[1],
                    }
                )
            owners[key] = row
    proposed_ids: set[tuple[str, str]] = set()
    for row in proposals:
        row["existing_match"] = "new"
        if row["source_content_sha256"] is None:
            issues.append(
                {
                    "status": "missing",
                    "source": "records",
                    "index": row["index"],
                    "rule": "content_fingerprint",
                }
            )
        for identifier in row["identifiers"]:
            key = (identifier["field"], identifier["target"])
            if key in proposed_ids:
                issues.append(
                    {
                        "status": "failed",
                        "source": "records",
                        "index": row["index"],
                        "rule": "target_collision",
                        "identifier": key[1],
                    }
                )
            proposed_ids.add(key)
            previous = owners.get(key)
            if previous is not None:
                first, second = previous["source_content_sha256"], row["source_content_sha256"]
                if first is None or second is None:
                    issues.append(
                        {
                            "status": "missing",
                            "source": "records",
                            "index": row["index"],
                            "rule": "existing_fingerprint",
                            "identifier": key[1],
                        }
                    )
                elif first != second:
                    issues.append(
                        {
                            "status": "failed",
                            "source": "records",
                            "index": row["index"],
                            "rule": "existing_content_conflict",
                            "identifier": key[1],
                        }
                    )
                else:
                    row["existing_match"] = "same_stored_fingerprint"
    known_targets = {
        identifier["target"] for row in proposals + catalog for identifier in row["identifiers"]
    }
    for row in proposals:
        for reference in row["references"]:
            if reference["target"] not in known_targets:
                issues.append(
                    {
                        "status": "missing",
                        "source": "records",
                        "index": row["index"],
                        "rule": "reference_target",
                        "identifier": reference["target"],
                    }
                )
    status = (
        "failed"
        if any(issue["status"] == "failed" for issue in issues)
        else "missing"
        if issues
        else "passed"
    )
    return {
        "status": status,
        "target_scheme": CURRENT,
        "mapping": LEGACY_TO_CURRENT,
        "proposed_quotas": proposed_quotas,
        "records": proposals,
        "issues": issues,
        "read_only": True,
        "release_authorized": False,
        "requires_revalidation": any(row["requires_revalidation"] for row in proposals),
        "scope": [
            "dataset_numbering",
            "declared_identifier_fields",
            "declared_references",
            "target_collisions",
        ],
    }
