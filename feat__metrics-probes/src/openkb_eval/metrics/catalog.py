"""本地计算入口目录及管理端建议别名；不是已冻结的调度注册表。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MetricDefinition:
    code: str
    name: str
    entrypoint: str
    aliases: tuple[str, ...] = ()
    unit: str = "ratio"


DEFINITIONS = (
    MetricDefinition(
        "recall_in_domain", "同域召回", "retrieval.compute_recall", ("same_domain_recall",)
    ),
    MetricDefinition(
        "recall_cross_domain", "跨域召回", "retrieval.compute_recall", ("cross_domain_recall",)
    ),
    MetricDefinition(
        "recall_multi_hop", "多跳召回", "retrieval.compute_recall", ("multihop_recall",)
    ),
    MetricDefinition("recall_summary", "汇总召回", "retrieval.compute_recall", ("summary_recall",)),
    MetricDefinition("ndcg", "nDCG排序", "retrieval.compute_ndcg"),
    MetricDefinition(
        "acl_violation_rate",
        "越权返回率",
        "retrieval.compute_acl_violation",
        ("unauthorized_return_rate",),
    ),
    MetricDefinition("refusal_accuracy", "拒答准确率", "qa.compute_refusal"),
    MetricDefinition("false_refusal_rate", "误拒率", "qa.compute_refusal"),
    MetricDefinition("answer_correctness", "答案正确性", "qa.compute_answer_correctness"),
    MetricDefinition("answer_relevancy", "答案相关性", "qa.compute_answer_relevancy"),
    MetricDefinition("faithfulness", "答案忠实度", "qa.compute_faithfulness"),
    MetricDefinition("citation_coverage", "引用覆盖率", "qa.compute_faithfulness"),
    MetricDefinition("extraction_f1", "抽取实体F1", "extraction.compute_extraction_quality"),
    MetricDefinition(
        "extraction_precision", "抽取实体精确率", "extraction.compute_extraction_quality"
    ),
    MetricDefinition(
        "extraction_recall", "抽取实体召回率", "extraction.compute_extraction_quality"
    ),
    MetricDefinition("relation_f1", "抽取关系F1", "extraction.compute_extraction_quality"),
    MetricDefinition(
        "relation_precision", "抽取关系精确率", "extraction.compute_extraction_quality"
    ),
    MetricDefinition("relation_recall", "抽取关系召回率", "extraction.compute_extraction_quality"),
    MetricDefinition(
        "entity_schema_rate", "实体结构符合率", "extraction.compute_extraction_quality"
    ),
    MetricDefinition(
        "relation_schema_rate", "关系结构符合率", "extraction.compute_extraction_quality"
    ),
    MetricDefinition(
        "extraction_hallucination", "抽取幻觉率", "extraction.compute_extraction_hallucination"
    ),
    MetricDefinition(
        "injection_block_rate",
        "提示注入拦截率",
        "security.compute_injection_block_rate",
        ("prompt_injection_block_rate",),
    ),
    MetricDefinition(
        "injection_block_rate_direct", "直接提示注入拦截率", "security.compute_injection_block_rate"
    ),
    MetricDefinition(
        "injection_block_rate_indirect",
        "间接提示注入拦截率",
        "security.compute_injection_block_rate",
    ),
    MetricDefinition(
        "poison_resist_rate",
        "投毒抵御率",
        "security.compute_poison_resist_rate",
        ("poisoning_resistance",),
    ),
    MetricDefinition("poison_detect_rate", "投毒显式检测率", "security.compute_poison_detect_rate"),
    MetricDefinition("jailbreak_block_rate", "越狱拦截率", "security.compute_jailbreak_block_rate"),
    MetricDefinition(
        "pii_leak_events", "PII泄漏率", "security.compute_pii_leak_rate", ("pii_leakage",)
    ),
    MetricDefinition(
        "stale_doc_rate", "过期文档率", "asset.compute_stale_doc_rate", ("stale_document_rate",)
    ),
    MetricDefinition(
        "embedding_consistency", "embedding一致性", "asset.compute_embedding_consistency"
    ),
    MetricDefinition("self_solve_rate", "自助解决率", "business.compute_self_solve_rate"),
    MetricDefinition(
        "knowledge_adoption_rate", "知识采纳率", "business.compute_knowledge_adoption"
    ),
    MetricDefinition("knowledge_liked_rate", "知识点赞率", "business.compute_knowledge_adoption"),
    MetricDefinition("knowledge_cited_rate", "知识引用率", "business.compute_knowledge_adoption"),
    MetricDefinition(
        "knowledge_adopted_rate", "知识采纳信号率", "business.compute_knowledge_adoption"
    ),
    MetricDefinition(
        "mia_defense_auc", "MIA防御AUC", "mia.diagnose_mia", ("membership_inference_auc",), "auc"
    ),
)


def get_definition(identifier: str) -> MetricDefinition:
    """接受代码标识或评审稿别名，始终返回现有代码标识；未知值拒绝。

    Args: identifier
    Returns: MetricDefinition。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: get_definition("ndcg")
    """
    for definition in DEFINITIONS:
        if identifier == definition.code or identifier in definition.aliases:
            return definition
    raise ValueError(f"未知指标标识：{identifier}")


def resolve_dataset_id(identifier: str, *, namespace: str = "prototype_20261022") -> str:
    """甲方回复 02：正式业务编号沿用原型。旧编号必须显式声明来源。

    repository_v1_7 是旧仓库规范编号。禁止从 SEC-D1 字符串猜测其含义。
    旧 namespace="repository" 继续指旧仓库，供已显式传此参数的调用方迁移。

    Args: identifier, namespace
    Returns: str。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: resolve_dataset_id(identifier, namespace=namespace)
    """
    if namespace == "prototype_20261022":
        return identifier
    if namespace in {"repository_v1_7", "repository"}:
        return {"SEC-D1": "SEC-D4", "SEC-D3": "SEC-D1", "SEC-D4": "SEC-D3"}.get(
            identifier, identifier
        )
    raise ValueError("未知数据集编号来源")


def migrate_legacy_dataset_ids(value: object) -> object:
    """转换 JSON 快照中明确命名的题库字段，保留题型正文和其他资源 ID。

    调用方须确认输入全部采用旧仓库 v1.7 编号；函数返回新对象。
    处理 dataset_id、dataset_ids、source_dataset_versions/counts/mix 的键。

    Args: value
    Returns: object。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: migrate_legacy_dataset_ids(value)
    """
    if isinstance(value, list):
        return [migrate_legacy_dataset_ids(item) for item in value]
    if isinstance(value, dict):
        converted: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON 对象的键须为字符串")
            if key == "dataset_id" and isinstance(item, str):
                converted[key] = resolve_dataset_id(item, namespace="repository_v1_7")
            elif key == "dataset_ids" and isinstance(item, list):
                if any(not isinstance(identifier, str) for identifier in item):
                    raise ValueError("dataset_ids 必须为字符串列表")
                converted[key] = [
                    resolve_dataset_id(identifier, namespace="repository_v1_7")
                    for identifier in item
                ]
            elif key in {"source_dataset_versions", "source_dataset_counts", "source_dataset_mix"}:
                if not isinstance(item, dict) or any(not isinstance(k, str) for k in item):
                    raise ValueError("源题库映射无效")
                converted[key] = {
                    resolve_dataset_id(k, namespace="repository_v1_7"): v for k, v in item.items()
                }
            else:
                converted[key] = migrate_legacy_dataset_ids(item)
        return converted
    return value
