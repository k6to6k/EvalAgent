"""Finite v1.3 local profile declarations, independent of legacy approvals."""
from typing import Any

from .contracts import canonical_sha256
from .errors import DomainError
from .v13 import QUOTAS, SPECIALIZED_FIELDS, V17_TO_BUSINESS, ReviewV3, Unit


def template(dataset: str) -> dict[str, Any]:
    if dataset not in QUOTAS:
        raise DomainError("UNKNOWN_DATASET", "数据集不属于新版十三类配置")
    return {
        "dataset": dataset, "quota": QUOTAS[dataset], "version": "s4-v1.3",
        "manual_version": "manual-v1.3", "title": dataset,
        "manual_text": "逐项核对冻结原文；专项字典与正式协议仍待外部确认。",
        "instructions": "保留独立核实、观测与原始封存记录。",
        "review_version": "openkb.s4-review.v3",
        "kind": "extraction" if dataset == "QA-D6" else "security" if dataset.startswith("SEC") else "qa",
        "input_schema": Unit.model_json_schema(), "review_schema": ReviewV3.model_json_schema(),
        "point_labels": ["correct", "partial", "wrong"], "evidence_labels": [0, 1, 2, 3],
        "blind_fields": ["unit_id", "dataset", "difficulty", "question", "paraphrases", "contexts", "payload", "text",
                         "acl_context", "time_context", "scope_context", "chunk", "corpus_id", "text_digest", "schema_version"],
        "review_fields": ["own_blind_submission", "original_draft", "contexts"],
        "locator_policy": {"unicode_half_open": True, "frozen_context": True},
        "pairing_strategy": "original_point_keys.v1.3",
        "specialized_fields": list(SPECIALIZED_FIELDS.get(dataset, [])),
        "vocabulary": {"status": "UNCONFIRMED", "version": None, "entity_types": [], "relation_types": [], "attack_types": []},
        "formal_enabled": False,
        "blocked_reasons": ["EXTERNAL_ALIGNMENT_NOT_CONFIRMED", "POLICY_J1_C1_PENDING"]
            + (["D6_VOCABULARY_UNCONFIRMED"] if dataset == "QA-D6" else [])
            + (["SEC_ATTACK_VOCABULARY_UNCONFIRMED"] if dataset == "SEC-D2" else [])
            + (["SEC_MIA_FORMULA_REVISION_PENDING"] if dataset == "SEC-D3" else []),
    }


def validate_snapshot(dataset: str, snapshot: dict[str, Any], *, legacy: bool = False, frozen: bool = False) -> None:
    baseline = template(dataset)
    if frozen and snapshot.get("dataset") != dataset and V17_TO_BUSINESS.get(str(snapshot.get("dataset"))) == dataset:
        baseline["dataset"] = snapshot["dataset"]
    if set(snapshot) != set(baseline):
        raise DomainError("PROFILE_FIELDS_INVALID", "配置字段须完整且不得附加执行字段")
    editable = {"title", "version", "manual_version", "manual_text", "instructions"}
    vocabulary = snapshot["vocabulary"]
    if not legacy and dataset in {"QA-D6", "SEC-D2"} and isinstance(vocabulary, dict) and vocabulary.get("status") == "APPROVED":
        required = {"entity_types", "relation_types"} if dataset == "QA-D6" else {"attack_type_details"}
        if (set(vocabulary) - {"status", "version", "entity_types", "relation_types", "attack_types", "attack_type_details"}
            or not isinstance(vocabulary.get("version"), str) or not vocabulary["version"].strip()
            or any(not isinstance(vocabulary.get(k), list) or not vocabulary[k]
                   or any(not isinstance(v, str) or not v.strip() for v in vocabulary[k]) for k in required)):
            raise DomainError("VOCABULARY_INVALID", "词表字段须提供正式版本和各类别清单")
        editable.add("vocabulary")
    if canonical_sha256({key: value for key, value in snapshot.items() if key not in editable}) != canonical_sha256({key: value for key, value in baseline.items() if key not in editable}):
        raise DomainError("PROFILE_CORE_RULE_IMMUTABLE", "核心量表、协议、外部字典及未批准出口不能由本地配置变更")
    for key in editable - {"vocabulary"}:
        if not isinstance(snapshot[key], str) or not snapshot[key].strip() or len(snapshot[key]) > (100 if key in {"version", "manual_version"} else 50000):
            raise DomainError("PROFILE_FIELDS_INVALID", "版本与说明字段须为有效非空文本")


def transition(state: str, action: str, revision: int, expected_revision: int,
               person_id: str, contributors: list[str], roles: list[str],
               signature: str, evidence: dict[str, Any]) -> str:
    if revision != expected_revision:
        raise DomainError("VERSION_CONFLICT", "记录已变化，请刷新后再操作")
    allowed = {"submit": ("DRAFT", "REVIEW", {"lead"}),
               "approve": ("REVIEW", "APPROVED", {"auditor"}),
               "retire": ("APPROVED", "RETIRED", {"lead", "auditor"})}
    if action not in allowed or state != allowed[action][0]:
        raise DomainError("PROFILE_TRANSITION_INVALID", "当前状态不允许该操作")
    if not allowed[action][2].intersection(roles):
        raise DomainError("FORBIDDEN", "当前角色无权执行该配置操作")
    if action == "approve":
        if not person_id or person_id in contributors:
            raise DomainError("INDEPENDENT_APPROVAL_REQUIRED", "配置须由不同真实人员独立批准")
        if not signature.strip() or not evidence:
            raise DomainError("APPROVAL_EVIDENCE_REQUIRED", "独立批准须有会话人员签名与受控审批依据")
    return allowed[action][1]


SPECIALIZED_HANDOFF_DATASETS = frozenset({"QA-D4", "QA-D6", "SEC-D1", "SEC-D2", "SEC-D3", "SEC-D4", "SEC-D5"})


def specialized_handoff(dataset: str, approval: dict[str, Any]) -> dict[str, str] | None:
    """An external approval can permit gold delivery with the specialized metric omitted."""
    evidence = approval.get("evidence", {})
    value = evidence.get("specialized_handoff")
    expected = "ANSWER_POINT_KAPPA" if dataset == "QA-D4" else "DOUBLE_REVIEW_ONLY"
    if dataset not in SPECIALIZED_HANDOFF_DATASETS or not isinstance(value, dict):
        return None
    if (value.get("dataset") != dataset or value.get("mode") != expected
        or not all(isinstance(value.get(k), str) and value[k].strip()
                   for k in ("rule_version", "s5_acceptance_ref"))):
        return None
    return {k:value[k] for k in ("dataset", "mode", "rule_version", "s5_acceptance_ref")}
