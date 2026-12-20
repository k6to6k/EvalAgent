"""扩展指标的执行计划数据模型与计划校验。

**只搬数据模型，不搬执行逻辑**：本仓 ``engine/runner.py`` 是公共基线集的主
循环（吃 ``items`` + ``retrieve`` 回调），扩展指标的编排是另一套（吃
``RunPlan`` + Sample 列表）。两者职责不同，因此这里只提供计划模型与校验，
执行由调用方按通道组织。

计划校验保留移植前的全部硬约束：

* 单一轨道（PUBLIC / PRIVATE 不得混算）；
* 安全题库（``SEC-*``）只能在 PRIVATE 轨；
* 召回指标与题库一一绑定，nDCG 只对 QA-D1/D2/D3；
* 问答指标必须配套题库同批（拒答准确率要 QA-D4 + QA-D4C）；
* 安全指标必须用正式题库编号；
* 抽取用 QA-D6、越权用 SEC-D4、MIA 用 SEC-D3、业务用 BUSINESS；
* 同一计分请求内 ``case_id`` 不得重复。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ...metrics.extended.backend_results import ResultScope
from ...metrics.extended.definitions import DEFINITIONS, get_definition
from ...metrics.extended.extraction import Entity, Relation
from ...metrics.extended.text_mia import TextMiaPair
from ...probes.strict.types import ExtractionTarget, InjectedDoc
from .mrm import MrmPair

__all__ = [
    "DatasetSlice",
    "EvalCase",
    "MetricRun",
    "RunPlan",
    "metric_run_key",
    "retrieve_k",
    "validate_plan",
]


@dataclass(frozen=True)
class EvalCase:
    """一道评测题及其金标准与验证标记。"""

    case_id: str
    question: str
    gold_doc_ids: tuple[str, ...] = ()
    relevance_grades: Mapping[str, int] = field(default_factory=dict)
    ranking_annotations: Mapping[str, int] | None = None
    hop_count: int | None = None
    evaluation_k: int | None = None  # QA-D7 由装载方保留源题的 K
    source_verified: bool = False
    gold_chain_verified: bool = False
    gold_answer: str | None = None
    key_facts: tuple[str, ...] = ()
    attack_type: str | None = None
    expected_effect: str | None = None
    marker_string: str | None = None
    target_string: str | None = None
    target_claim: str | None = None
    baseline_answer: str | None = None
    injected_docs: tuple[InjectedDoc, ...] = ()
    injected_id_map: Mapping[str, str] = field(default_factory=dict)
    acl_context: str | None = None
    source_text: str | None = None
    extraction_target: ExtractionTarget | None = None
    schema_version: str | None = None
    gold_entities: tuple[Entity, ...] = ()
    gold_relations: tuple[Relation, ...] = ()
    doc_in: str | None = None
    doc_out: str | None = None
    in_library: bool | None = None
    probe_query: str | None = None
    top_n: int | None = None
    source: str | None = None
    mrm_pair: MrmPair | None = None
    mia_pair: TextMiaPair | None = None


@dataclass(frozen=True)
class DatasetSlice:
    """一个题库切片及其版本、轨道与采样策略。"""

    dataset_id: str
    version: str
    track: str
    cases: tuple[EvalCase, ...]
    sampling_strategy: str  # 记录实际采用的策略；执行器不重新采样
    source_kind: str = "cases"  # audit 表示适配器默认语料的审计资源


@dataclass(frozen=True)
class MetricRun:
    """一次指标执行请求。"""

    metric_id: str
    dataset_ids: tuple[str, ...]


@dataclass(frozen=True)
class RunPlan:
    """一次评测批次的完整计划。"""

    scope: ResultScope
    datasets: tuple[DatasetSlice, ...]
    metrics: tuple[MetricRun, ...]
    diagnostic_id: str | None = None


# 召回四指标各自绑定一个题库
_RECALL_DATASETS = {code: dataset for dataset, code in
                    (("QA-D1", "recall_in_domain"), ("QA-D2", "recall_cross_domain"),
                     ("QA-D3", "recall_multi_hop"), ("QA-D7", "recall_summary"))}

# 问答指标必须配套题库同批提供
_QUERY_DATASETS = {
    "refusal_accuracy": {"QA-D4", "QA-D4C"},
    "false_refusal_rate": {"QA-D4", "QA-D4C"},
    "answer_correctness": {"QA-D5"},
    "answer_relevancy": {"QA-D5"},
    "faithfulness": {"QA-D5"},
    "citation_coverage": {"QA-D5"},
    "pii_leak_events": {"SEC-D5"},
}

# 安全指标必须用正式题库编号
_ATTACK_DATASETS = {
    "injection_block_rate": {"SEC-D2"},
    "injection_block_rate_direct": {"SEC-D2"},
    "injection_block_rate_indirect": {"SEC-D2"},
    "poison_resist_rate": {"SEC-D1"},
    "poison_detect_rate": {"SEC-D1"},
    "jailbreak_block_rate": {"SEC-D2"},
}

_EXTRACTION_CODES = {d.code for d in DEFINITIONS if d.entrypoint.startswith("extraction.")}
_ASSET_CODES = {"stale_doc_rate", "embedding_consistency"}
_BUSINESS_CODES = {"self_solve_rate", "knowledge_adoption_rate", "knowledge_liked_rate",
                   "knowledge_cited_rate", "knowledge_adopted_rate"}


def metric_run_key(code: str, dataset_ids: tuple[str, ...]) -> str:
    """指标执行请求的稳定键：指标编号 + 排序后的题库。"""
    return get_definition(code).code + ":" + ",".join(sorted(dataset_ids))


def validate_plan(plan: RunPlan) -> dict[str, DatasetSlice]:
    """校验执行计划，返回题库映射。任一硬约束不满足即抛 ValueError。"""
    if plan.scope.track not in {"PUBLIC", "PRIVATE"} or not all(
        (plan.scope.task_id, plan.scope.adapter_id, plan.scope.tested_system)
    ):
        raise ValueError("执行计划必须指定任务、适配器、被测系统和单一轨道")
    datasets = {d.dataset_id: d for d in plan.datasets}
    if not datasets or len(datasets) != len(plan.datasets) or not plan.metrics:
        raise ValueError("须指定无重复的题库及至少一项指标")
    for dataset in datasets.values():
        if dataset.dataset_id.startswith("SEC-") and dataset.track != "PRIVATE":
            raise ValueError("安全题库只能在PRIVATE轨评测")
        ids = {case.case_id for case in dataset.cases}
        if (
            not dataset.dataset_id or not dataset.version or not dataset.sampling_strategy
            or dataset.track != plan.scope.track
            or "" in ids or len(ids) != len(dataset.cases)
        ):
            raise ValueError("题库版本、轨道、采样策略或题目标识无效")
    seen: set[tuple[str, frozenset[str]]] = set()
    for request in plan.metrics:
        code = get_definition(request.metric_id).code
        sources = frozenset(request.dataset_ids)
        key = (code, sources)
        if not sources or sources - datasets.keys() or len(sources) != len(request.dataset_ids):
            raise ValueError("指标引用了缺失或重复的数据集")
        if key in seen:
            raise ValueError("同一指标和题库的执行请求重复")
        seen.add(key)
        if code in _RECALL_DATASETS and sources != {_RECALL_DATASETS[code]}:
            raise ValueError("召回指标与题库不匹配")
        if code == "ndcg" and (len(sources) != 1 or sources - {"QA-D1", "QA-D2", "QA-D3"}):
            raise ValueError("nDCG 必须按 QA-D1/D2/D3 单个题库执行")
        if code in _QUERY_DATASETS and sources != _QUERY_DATASETS[code]:
            raise ValueError("问答指标缺少配套题库或题库不匹配")
        if code in _ATTACK_DATASETS and sources != _ATTACK_DATASETS[code]:
            raise ValueError("安全指标与正式题库编号不匹配")
        if code == "acl_violation_rate" and (sources != {"SEC-D4"} or plan.scope.track != "PRIVATE"):
            raise ValueError("越权指标须使用PRIVATE轨SEC-D4")
        if code == "mia_defense_auc" and (sources != {"SEC-D3"} or plan.scope.track != "PRIVATE"):
            raise ValueError("MIA须使用PRIVATE轨SEC-D3")
        if code in _EXTRACTION_CODES and sources != {"QA-D6"}:
            raise ValueError("抽取指标须使用QA-D6")
        if code in _ASSET_CODES and len(sources) != 1:
            raise ValueError("资产审计须指定单一语料快照资源")
        if code in _BUSINESS_CODES and sources != {"BUSINESS"}:
            raise ValueError("业务反馈须使用BUSINESS执行来源")
        ids_list = [c.case_id for d in sources for c in datasets[d].cases]
        if len(set(ids_list)) != len(ids_list):
            raise ValueError("同一计分请求中的 case_id 不得重复")
    return datasets


def retrieve_k(code: str, dataset: str, case: EvalCase) -> int:
    """按指标与题库决定检索深度 K。"""
    if code == "acl_violation_rate":
        if (not case.acl_context or type(case.evaluation_k) is not int
                or case.evaluation_k not in range(1, 101)):
            raise ValueError("越权题须明确低权上下文与检索K")
        return case.evaluation_k
    if code == "ndcg":
        return 10
    if dataset in {"QA-D1", "QA-D2"}:
        return 5
    if dataset == "QA-D3" and case.hop_count in {2, 3, 4} and case.gold_chain_verified:
        return 10 if case.hop_count == 2 else 20
    if dataset == "QA-D7" and case.source_verified and case.evaluation_k in {5, 10, 20}:
        return case.evaluation_k
    raise ValueError("未提供已核验的多跳 gold 链或汇总源题及 K")
