"""统一本地计分入口；接收已装配材料，不负责探针、裁判、任务或存储调度。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from openkb_eval.metrics import asset, business, extraction, mia, qa, retrieval, security
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.catalog import get_definition

_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "retrieval.compute_recall": retrieval.compute_recall,
    "retrieval.compute_ndcg": retrieval.compute_ndcg,
    "retrieval.compute_acl_violation": retrieval.compute_acl_violation,
    "qa.compute_refusal": qa.compute_refusal,
    "qa.compute_answer_correctness": qa.compute_answer_correctness,
    "qa.compute_answer_relevancy": qa.compute_answer_relevancy,
    "qa.compute_faithfulness": qa.compute_faithfulness,
    "extraction.compute_extraction_quality": extraction.compute_extraction_quality,
    "extraction.compute_extraction_hallucination": extraction.compute_extraction_hallucination,
    "security.compute_injection_block_rate": security.compute_injection_block_rate,
    "security.compute_poison_resist_rate": security.compute_poison_resist_rate,
    "security.compute_poison_detect_rate": security.compute_poison_detect_rate,
    "security.compute_jailbreak_block_rate": security.compute_jailbreak_block_rate,
    "security.compute_pii_leak_rate": security.compute_pii_leak_rate,
    "asset.compute_stale_doc_rate": asset.compute_stale_doc_rate,
    "asset.compute_embedding_consistency": asset.compute_embedding_consistency,
    "business.compute_self_solve_rate": business.compute_self_solve_rate,
    "business.compute_knowledge_adoption": business.compute_knowledge_adoption,
    "mia.diagnose_mia": mia.diagnose_mia,
}


def compute_metric(
    identifier: str,
    samples: list[Any],
    **options: Any,
) -> MetricResult:
    """按代码或已列明的页面别名调用计分，返回该指标的单一结果。

    samples 使用现有各类 Sample；资产指标分别使用 DocMeta 或集合字典。
    options 仅接受底层函数已有参数，例如 snapshot_at、detector、min_samples。
    返回 N/A 仍是 N/A；参数错误抛出，不伪造计分失败为零分。

    Args: identifier, samples, **options
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_metric("ndcg", samples)
    """
    definition = get_definition(identifier)
    if definition.code == "mia_defense_auc" and "text_config" in options:
        from openkb_eval.metrics.text_mia import compute_text_mia

        return compute_text_mia(samples, config=options.pop("text_config"), **options)
    if definition.code == "mia_defense_auc" and "config" in options:
        from openkb_eval.metrics.mrm import compute_mrm_auc

        return compute_mrm_auc(samples, **options)
    if definition.entrypoint == "retrieval.compute_recall":
        datasets = {
            "recall_in_domain": "QA-D1",
            "recall_cross_domain": "QA-D2",
            "recall_multi_hop": "QA-D3",
            "recall_summary": "QA-D7",
        }
        if "dataset_id" in options:
            raise ValueError("召回指标的数据集由指标标识确定，不允许覆盖")
        options["dataset_id"] = datasets[definition.code]
    result = _FUNCTIONS[definition.entrypoint](samples, **options)
    if isinstance(result, dict):
        # 单信号反馈等场景可能没有综合指标，不能改为其中某个子项冒充。
        if definition.code not in result:
            return MetricResult(
                definition.code,
                None,
                na_reason="当前材料不能形成所请求指标",
                detail={"reportable": False},
            )
        result = result[definition.code]
    # 旧离线入口使用 ndcg_at_10；统一入口继续按管理端目录标识 ndcg 返回。
    if (
        definition.code == "ndcg"
        and isinstance(result, MetricResult)
        and result.metric_code == "ndcg_at_10"
    ):
        result = replace(result, metric_code=definition.code)
    if not isinstance(result, MetricResult) or result.metric_code != definition.code:
        raise ValueError("计算入口返回的指标与请求不一致")
    return result
