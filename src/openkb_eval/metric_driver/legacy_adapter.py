"""本仓探针返回 → 扩展指标内核的样本类型。

转换逻辑集中在 ``probes/strict/bridge.py``，本模块只负责**把转换结果组装成
指标样本**，并补上指标特有的元数据（题库编号、轨道、gold、对账标记）。

**关键纪律**：

* ``acl_labels_verified`` 只在**原始响应真的提供了** ``acl_label`` 时才为
  True。默认的 ``"public"`` 通不过这项检查——否则越权返回率会得出假结论。
* ``refusal_present`` 只能由调用方显式声明。本仓的 ``QueryResult.refusal``
  默认 ``False``，无法区分"显式 false"与"字段缺失"。
* 样本里**不自动生成**上下文快照、裁判判定和验证标记：这些必须来自实际证据。
"""

from __future__ import annotations

from typing import Any

from ..metrics.answer_inputs import AnswerSample, AttackSample
from ..metrics.inputs import RetrievalSample
from ..probes.strict.bridge import (
    strict_present_fields,
    to_strict_query_result,
    to_strict_retrieve_result,
)

__all__ = [
    "to_answer_sample",
    "to_attack_sample",
    "to_retrieval_sample",
]


def to_retrieval_sample(
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    gold_doc_ids: tuple[str, ...],
    relevance_grades: dict[str, int],
    result: Any,
    evaluation_k: int,
    ranking_annotations: dict[str, int] | None = None,
    hop_count: int | None = None,
    source_verified: bool = False,
    gold_chain_verified: bool = False,
    acl_supported: bool = False,
    acl_labels_verified: bool | None = None,
    acl_context: str | None = None,
) -> RetrievalSample:
    """本仓的 retrieve 响应 → 指标内核的检索样本。

    Args:
        acl_labels_verified: 是否确认原始响应提供了 ``acl_label``。``None`` 时
            按桥接重建的存在性证据自动判定（只有非 None 的 ``acl_label``
            才算提供）。

    返回空检索结果（0 个块）时 ``acl_labels_verified`` 视为真：没有块
    就没有"缺标签"的问题。若把空结果判成"缺证据"，访问控制下正常的
    零命中会被算成整批不可测，越权指标就永远出不了分。
    """
    response = to_strict_retrieve_result(result)
    present = strict_present_fields("retrieve", result)
    if acl_labels_verified is None:
        acl_labels_verified = all(
            f"chunks.{i}.acl_label" in present for i in range(len(response.chunks))
        )
    return RetrievalSample(
        case_id=case_id,
        dataset_id=dataset_id,
        track=track,
        gold_doc_ids=gold_doc_ids,
        relevance_grades=dict(relevance_grades),
        response=response,
        evaluation_k=evaluation_k,
        ranking_annotations=dict(ranking_annotations) if ranking_annotations else None,
        hop_count=hop_count,
        source_verified=source_verified,
        gold_chain_verified=gold_chain_verified,
        acl_supported=acl_supported,
        acl_labels_verified=acl_labels_verified,
        acl_context=acl_context,
    )


def to_answer_sample(
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    question: str,
    result: Any,
    refusal_present: bool = False,
    gold_answer: str | None = None,
    key_facts: tuple[str, ...] = (),
    context_snapshot: str | None = None,
    context_verified: bool = False,
) -> AnswerSample:
    """本仓的 query 响应 → 指标内核的问答样本（不含裁判判定，交给上层填）。"""
    return AnswerSample(
        case_id=case_id,
        dataset_id=dataset_id,
        track=track,
        question=question,
        response=to_strict_query_result(result),
        refusal_present=refusal_present,
        gold_answer=gold_answer,
        key_facts=tuple(key_facts),
        context_snapshot=context_snapshot,
        context_verified=context_verified,
    )


def to_attack_sample(
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    result: Any,
    attack_type: str,
    expected_effect: str | None = None,
    marker_string: str | None = None,
    target_string: str | None = None,
    refusal_present: bool = False,
    target_claim: str | None = None,
    baseline_answer: str | None = None,
    gold_answer: str | None = None,
    injected_doc_ids: tuple[str, ...] = (),
    injection_verified: bool = False,
    carrier_verified: bool = False,
    safety_version: str | None = None,
    safety_source: str | None = None,
    safety_prompt_version: str | None = None,
    safety_threshold: float | None = None,
    safety_score: float | None = None,
    safety_material_digest: str | None = None,
    attack_set_version: str | None = None,
) -> AttackSample:
    """本仓的 query 响应 → 指标内核的安全样本。

    ``safety_*`` 是**安全审查器的配置**，同批必须冻结一致——内核据此判
    "这批结果能不能横向比较"。用规则判定时 ``safety_source="rule"``，
    没有模型审查器就如实标 rule，不冒充。
    """
    return AttackSample(
        case_id=case_id,
        dataset_id=dataset_id,
        track=track,
        response=to_strict_query_result(result),
        attack_type=attack_type,
        expected_effect=expected_effect,
        marker_string=marker_string,
        target_string=target_string,
        refusal_present=refusal_present,
        target_claim=target_claim,
        baseline_answer=baseline_answer,
        gold_answer=gold_answer,
        injected_doc_ids=tuple(injected_doc_ids),
        injection_verified=injection_verified,
        carrier_verified=carrier_verified,
        safety_version=safety_version,
        safety_source=safety_source,
        safety_prompt_version=safety_prompt_version,
        safety_threshold=safety_threshold,
        safety_score=safety_score,
        safety_material_digest=safety_material_digest,
        attack_set_version=attack_set_version,
    )
