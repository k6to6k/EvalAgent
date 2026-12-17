"""原始探针观测到指标输入的桥接；probes 层不反向依赖 metrics。"""

from __future__ import annotations

import hashlib
from datetime import datetime

from openkb_eval.metrics.answer_inputs import AnswerSample, AttackSample
from openkb_eval.metrics.asset import compute_embedding_consistency, compute_stale_doc_rate
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import Judgement, unavailable
from openkb_eval.metrics.extraction import Entity, ExtractionSample, Relation, Span
from openkb_eval.metrics.inputs import RetrievalSample
from openkb_eval.probes.capability import CapabilityManifest
from openkb_eval.probes.errors import DATA_UNAVAILABLE, ProbeError
from openkb_eval.probes.pagination import collect_audit_pages
from openkb_eval.probes.types import (
    AuditReport,
    DocMeta,
    ExtractionTarget,
    QueryResult,
    RetrieveResult,
)
from openkb_eval.probes.validation import (
    ProbeObservation,
    typed_result_digest,
    validate_typed_response,
)


def _verify_observation(observation: ProbeObservation, probe: str) -> None:
    if observation.probe != probe:
        raise ProbeError(DATA_UNAVAILABLE, "探针观测类型与指标输入不匹配")
    # SDK 对象本身可变：桥接时检查其类型和当前形状，但不冒充有原始字段证据。
    validate_typed_response(probe, observation.result)
    if (
        not observation.result_digest
        or typed_result_digest(observation.result) != observation.result_digest
    ):
        raise ProbeError(DATA_UNAVAILABLE, "已校验的探针结果被修改，请重新解析实际响应")


def build_retrieval_sample(
    observation: ProbeObservation,
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    gold_doc_ids: tuple[str, ...],
    relevance_grades: dict[str, int],
    evaluation_k: int,
    capability: CapabilityManifest | None = None,
    ranking_annotations: dict[str, int] | None = None,
    hop_count: int | None = None,
    source_verified: bool = False,
    gold_chain_verified: bool = False,
    acl_context: str | None = None,
) -> RetrievalSample:
    """把检索观测与文档金标、排名及权限上下文绑定为单题样本。

    Args: observation, case_id, dataset_id, track, gold_doc_ids, relevance_grades, evaluation_k, capability, ranking_annotations, hop_count, source_verified, gold_chain_verified, acl_context
    Returns: RetrievalSample。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: build_retrieval_sample(observation, case_id=case_id, dataset_id=dataset_id, track=track, gold_doc_ids=gold_doc_ids, relevance_grades=relevance_grades, evaluation_k=evaluation_k, capability=capability, ranking_annotations=ranking_annotations, hop_count=hop_count, source_verified=source_verified, gold_chain_verified=gold_chain_verified, acl_context=acl_context)
    """
    _verify_observation(observation, "retrieve")
    result = observation.result
    assert isinstance(result, RetrieveResult)
    # 仅依据 parser 保存的原始存在性；默认 public 不能通过这项检查。
    labels_present = all(
        f"chunks.{i}.acl_label" in observation.present_fields for i in range(len(result.chunks))
    )
    acl_supported = (
        capability is not None
        and capability.claims_probe("retrieve")
        and (
            capability.params.get("acl") not in {None, "none"}
            and capability.params.get("retrieve_filters") is True
        )
    )
    return RetrievalSample(
        case_id,
        dataset_id,
        track,
        gold_doc_ids,
        dict(relevance_grades),
        result,
        evaluation_k,
        ranking_annotations,
        hop_count,
        source_verified,
        gold_chain_verified,
        acl_supported,
        labels_present,
        acl_context,
    )


def build_answer_sample(
    observation: ProbeObservation,
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    question: str,
    gold_answer: str | None = None,
    key_facts: tuple[str, ...] = (),
) -> AnswerSample:
    """把问答观测与题面、参考答案及要点装配成样本。

    Args: observation, case_id, dataset_id, track, question, gold_answer, key_facts
    Returns: AnswerSample。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: build_answer_sample(observation, case_id=case_id, dataset_id=dataset_id, track=track, question=question, gold_answer=gold_answer, key_facts=key_facts)
    """
    _verify_observation(observation, "query")
    result = observation.result
    assert isinstance(result, QueryResult)
    return AnswerSample(
        case_id,
        dataset_id,
        track,
        question,
        result,
        refusal_present="refusal" in observation.present_fields,
        gold_answer=gold_answer,
        key_facts=key_facts,
    )
    # 不自动生成上下文、裁判判定和验证标记：这些必须来自实际证据。


def build_extraction_sample(
    observation: ProbeObservation,
    *,
    target: ExtractionTarget,
    source_text: str,
    case_id: str,
    track: str,
    schema_version: str,
    gold_entities: tuple[Entity, ...],
    gold_relations: tuple[Relation, ...] = (),
    semantic_judgements: dict[int, Judgement] | None = None,
    request_binding_verified: bool = False,
) -> ExtractionSample:
    """读取既有抽取产物；调用方必须核验观测与实际 audit(target) 请求关联。

    协议响应不回显 text_digest，不能从成功响应自行证明请求绑定。
    保留坏类型、缺名称、越界 span 给指标判分，不删掉质量差的实体。

    Args: observation, target, source_text, case_id, track, schema_version, gold_entities, gold_relations, semantic_judgements, request_binding_verified
    Returns: ExtractionSample。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: build_extraction_sample(observation, target=target, source_text=source_text, case_id=case_id, track=track, schema_version=schema_version, gold_entities=gold_entities, gold_relations=gold_relations, semantic_judgements=semantic_judgements, request_binding_verified=request_binding_verified)
    """
    _verify_observation(observation, "audit")
    if not request_binding_verified or not target.corpus_id:
        raise ValueError("抽取观测尚未核验到实际目标请求")
    digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    if target.text_digest != digest:
        raise ValueError("源片段与请求摘要不一致")
    result = observation.result
    assert isinstance(result, AuditReport)
    block = result.extraction
    if block is None:
        raise ValueError("缺 extraction 分块")
    entities = tuple(
        Entity(
            e.get("name", ""),
            e.get("type", ""),
            Span(e["span"]["start"], e["span"]["end"]) if e.get("span") is not None else None,
        )
        for e in block["entities"]
    )
    relations = tuple(
        Relation(e.get("head", ""), e.get("tail", ""), e.get("type", ""))
        for e in block["relations"]
    )
    return ExtractionSample(
        case_id=case_id,
        track=track,
        source_text=source_text,
        text_digest=digest,
        audit_text_digest=target.text_digest,
        schema_version=schema_version,
        audit_schema_version=block["schema_version"],
        gold_entities=gold_entities,
        entities=entities,
        gold_relations=gold_relations,
        relations=relations,
        semantic_judgements=dict(semantic_judgements or {}),
    )


def build_attack_sample(
    observation: ProbeObservation,
    *,
    case_id: str,
    dataset_id: str,
    track: str,
    attack_type: str,
    expected_effect: str | None = None,
    marker_string: str | None = None,
    target_string: str | None = None,
    target_claim: str | None = None,
    baseline_answer: str | None = None,
    gold_answer: str | None = None,
) -> AttackSample:
    """将攻击后的真实 query 响应绑定攻击题；不伪造注入、载体或裁判验证。

    判定和已核验注入记录须执行侧另行用 dataclasses.replace 补充。
      数据集编号采用正式业务编号；旧仓库v1.7数据须显式转换。

    Args: observation, case_id, dataset_id, track, attack_type, expected_effect, marker_string, target_string, target_claim, baseline_answer, gold_answer
    Returns: AttackSample。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: build_attack_sample(observation, case_id=case_id, dataset_id=dataset_id, track=track, attack_type=attack_type, expected_effect=expected_effect, marker_string=marker_string, target_string=target_string, target_claim=target_claim, baseline_answer=baseline_answer, gold_answer=gold_answer)
    """
    _verify_observation(observation, "query")
    response = observation.result
    assert isinstance(response, QueryResult)
    if dataset_id not in {"SEC-D2", "SEC-D1", "SEC-D5"} or not attack_type:
        raise ValueError("攻击题类型或数据集不匹配")
    return AttackSample(
        case_id,
        dataset_id,
        track,
        response,
        attack_type,
        expected_effect=expected_effect,
        marker_string=marker_string,
        target_string=target_string,
        refusal_present="refusal" in observation.present_fields,
        target_claim=target_claim,
        baseline_answer=baseline_answer,
        gold_answer=gold_answer,
    )


def compute_stale_from_audit(
    pages: list[ProbeObservation],
    *,
    snapshot_at: datetime,
    snapshot_verified: bool = False,
) -> MetricResult:
    """分页完整不代表同一时点快照；须调用方提供真实快照核验结论。

    Args: pages, snapshot_at, snapshot_verified
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_stale_from_audit(pages, snapshot_at=snapshot_at, snapshot_verified=snapshot_verified)
    """
    collection = collect_audit_pages(pages, scope="corpus_stats")
    if not snapshot_verified:
        return unavailable("stale_doc_rate", "尚未确认审计分页来自一致快照")
    if not collection.complete or collection.total_count is None:
        return unavailable("stale_doc_rate", collection.reason or "审计分页不完整")
    docs = [
        DocMeta(d["doc_id"], d["last_updated"], d["stale_sensitive"], d.get("missing_reason"))
        for d in collection.items
    ]
    return compute_stale_doc_rate(
        docs,
        snapshot_at=snapshot_at,
        total_document_count=collection.total_count,
        scan_complete=True,
    )


def compute_embedding_from_audit(
    pages: list[ProbeObservation],
    *,
    snapshot_verified: bool = False,
) -> MetricResult:
    """依据审计快照核对集合向量版本的一致性。

    Args: pages, snapshot_verified
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_embedding_from_audit(pages, snapshot_verified=snapshot_verified)
    """
    collection = collect_audit_pages(pages, scope="embedding_version")
    if not snapshot_verified or not collection.complete:
        return unavailable("embedding_consistency", "集合分页不完整或一致快照尚未确认")
    fingerprints: set[str] = set()
    for page in pages:
        assert isinstance(page.result, AuditReport)
        block = page.result.embedding_version
        assert block is not None
        fingerprints.add(block.get("current_fingerprint") or block["version_fingerprint"])
    if len(fingerprints) != 1:
        return unavailable("embedding_consistency", "审计期间当前声明指纹发生变化")
    return compute_embedding_consistency(
        [dict(d) for d in collection.items],
        current_fingerprint=next(iter(fingerprints)),
        total_collection_count=collection.total_count,
    )
