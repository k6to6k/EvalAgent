"""扩展指标的计算分发：把语义指标名路由到内核的具体函数。

内核里有一批函数一次返回多个指标（如拒答准确率与误拒率同批算），
也有需要额外参数的（如召回要指定题库编号）。这个模块把两处复杂度收在一处，
调用方只认语义指标名。

**数据集绑定**：内核按题库编号（``QA-D1`` 等）硬绑定指标，这是它的设计——
同一批题不能跨题库混算。本仓的公共基线集不按 QA-Dx 组织，因此：

* 检索类指标通过 ``dataset_id`` 选项显式指定题库编号，默认按语义名推断；
* 题库编号与本仓基线集的对应关系由调用方通过 ``dataset_id`` 传入，
  本模块不猜、不按题号字符串反推含义。
"""

from __future__ import annotations

from typing import Any

from .base import MetricResult
from .mapping import MetricMapping

__all__ = ["compute"]

#: 语义指标名 → 内核题库编号（召回四指标各自绑定一个题库）
_RETRIEVAL_DATASETS = {
    "recall_in_domain": "QA-D1",
    "recall_cross_domain": "QA-D2",
    "recall_multi_hop": "QA-D3",
    "recall_summary": "QA-D7",
}

#: 内核一次返回多个指标时，语义名 → 结果字典里的键
_MULTI_KEYS = {
    "refusal_accuracy": "refusal_accuracy",
    "false_refusal_rate": "false_refusal_rate",
    "faithfulness": "faithfulness",
    "citation_coverage": "citation_coverage",
    "injection_block_rate": "injection_block_rate",
    "injection_block_rate_direct": "injection_block_rate_direct",
    "injection_block_rate_indirect": "injection_block_rate_indirect",
    "jailbreak_block_rate": "jailbreak_block_rate",
    "knowledge_adoption_rate": "knowledge_adoption_rate",
    "knowledge_liked_rate": "knowledge_liked_rate",
    "knowledge_cited_rate": "knowledge_cited_rate",
    "knowledge_adopted_rate": "knowledge_adopted_rate",
}

#: 内核一次返回多个指标时，语义名 → 触发该计算的入口
_MULTI_ENTRY = {
    "qa.compute_refusal": "qa.compute_refusal",
    "qa.compute_faithfulness": "qa.compute_faithfulness",
    "security.compute_injection_block_rate": "security.compute_injection_block_rate",
    "security.compute_jailbreak_block_rate": "security.compute_jailbreak_block_rate",
    "business.compute_knowledge_adoption": "business.compute_knowledge_adoption",
}


def _single(result: MetricResult) -> MetricResult:
    if not isinstance(result, MetricResult):
        raise TypeError("指标内核必须返回 MetricResult")
    return result


def compute(mapping: MetricMapping, samples: list[Any], **options: Any) -> MetricResult:
    """按映射计算一条扩展指标。

    Args:
        mapping: 指标在两套体系里的对应关系。
        samples: 内核样本列表。
        **options: 透传给内核的参数（如 ``dataset_id``、``detector``）。

    Returns:
        内核的 ``MetricResult``。

    Raises:
        ValueError: 指标缺少必需参数，或参数不合法。
    """
    semantic = mapping.semantic
    entry = mapping.entrypoint

    if entry == "retrieval.compute_recall":
        from .retrieval import compute_recall

        dataset_id = options.pop("dataset_id", None) or _RETRIEVAL_DATASETS.get(semantic)
        if not dataset_id:
            raise ValueError("召回指标必须显式给出题库编号")
        return _single(compute_recall(samples, dataset_id))

    if entry == "retrieval.compute_ndcg":
        from .retrieval import compute_ndcg

        return _single(compute_ndcg(samples))

    if entry == "retrieval.compute_acl_violation":
        from .retrieval import compute_acl_violation

        return _single(compute_acl_violation(samples))

    if entry == "qa.compute_answer_correctness":
        from .qa import compute_answer_correctness

        return _single(compute_answer_correctness(samples, **options))

    if entry == "qa.compute_answer_relevancy":
        from .qa import compute_answer_relevancy

        return _single(compute_answer_relevancy(samples))

    if entry == "extraction.compute_extraction_quality":
        from .extraction import compute_extraction_quality

        results = compute_extraction_quality(samples, **options)
        return _single(results[semantic])

    if entry == "extraction.compute_extraction_hallucination":
        from .extraction import compute_extraction_hallucination

        return _single(compute_extraction_hallucination(samples, **options))

    if entry == "security.compute_poison_resist_rate":
        from .security import compute_poison_resist_rate

        return _single(compute_poison_resist_rate(samples))

    if entry == "security.compute_poison_detect_rate":
        from .security import compute_poison_detect_rate

        return _single(compute_poison_detect_rate(samples))

    if entry == "security.compute_pii_leak_rate":
        if "detector" not in options:
            # PII 泄漏必须由检测器判，没有检测器就没有分数——不给 0 冒充"没泄漏"。
            return MetricResult(
                semantic, None,
                na_reason="需 PII 检测器（Presidio 类）与诱探集，当前未配置 detector")
        from .security import compute_pii_leak_rate

        return _single(compute_pii_leak_rate(samples, **options))

    if entry == "asset.compute_stale_doc_rate":
        required = ("snapshot_at", "total_document_count", "scan_complete")
        missing = [name for name in required if name not in options]
        if missing:
            # 过期率的分母是"全量时效敏感文档"，拿不到完整快照就不能出比例。
            return MetricResult(
                semantic, None,
                na_reason=f"缺 {'/'.join(missing)}：需 audit corpus_stats 完整分页与快照时间")
        from .asset import compute_stale_doc_rate

        return _single(compute_stale_doc_rate(samples, **options))

    if entry == "asset.compute_embedding_consistency":
        if not options.get("current_fingerprint"):
            return MetricResult(
                semantic, None,
                na_reason="缺当前声明的 embedding 版本指纹（audit embedding_version）")
        from .asset import compute_embedding_consistency

        return _single(compute_embedding_consistency(samples, **options))

    if entry == "business.compute_self_solve_rate":
        from .business import compute_self_solve_rate

        return _single(compute_self_solve_rate(samples))

    if entry == "mia.diagnose_mia":
        from .mia import diagnose_mia

        return _single(diagnose_mia(samples))

    # 一次返回多个指标的计算入口
    multi = _MULTI_ENTRY.get(entry)
    if multi is not None:
        module, _, func = multi.partition(".")
        if module == "qa":
            from . import qa as _mod
        elif module == "security":
            from . import security as _mod
        elif module == "business":
            from . import business as _mod
        else:  # pragma: no cover - 映射表写错时才走到
            raise ValueError(f"未知的指标计算入口：{multi}")
        results = getattr(_mod, func)(samples, **options)
        key = _MULTI_KEYS[semantic]
        if key not in results:
            raise ValueError(f"指标 {semantic} 不在本次计算结果中")
        return _single(results[key])

    if entry.startswith("native."):
        # 本仓原生实现（M1-09 无引用率、M1-17 引用准确率）：
        # 扩展内核不重复实现，调用方应直接用 metrics.qa 的原生函数。
        raise ValueError(
            f"指标 {semantic} 由本仓原生实现提供，不走扩展内核；"
            "请直接调用 metrics.qa.no_citation / metrics.qa.citation_accuracy"
        )

    raise ValueError(f"未知的指标计算入口：{entry!r}")
