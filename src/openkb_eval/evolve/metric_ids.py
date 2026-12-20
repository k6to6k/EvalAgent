"""[ENG] 指标标识三层映射（对齐第三次对接 2026-11-22）。

## 为什么需要这一层

指标存在三套写法，不同环节各用一套：

| 写法 | 例子 | 谁在用 |
|---|---|---|
| **规范编码** `code` | `recall_cross_domain` | 第三次对接的目录、计分执行器；**请求推荐用这个** |
| **页面别名** `web_response_id` | `cross_domain_recall` | 评测侧 HTTP 返回的部分字段（契约 §1 已承认） |
| **历史编号**（本仓库早期） | `M1-02` | 本仓库既有代码、示例规则、场景夹具 |

契约《智能体组接口契约》§1 原文：

> 「当前 HTTP 部分返回仍使用页面别名，例如 ``recall_in_domain`` → ``same_domain_recall``、
> ``acl_violation_rate`` → ``unauthorized_return_rate``、``mia_defense_auc`` →
> ``membership_inference_auc``。目录同时给出 code、aliases 及 web_response_id；
> **请求可用规范 ID，消费时按映射归一**。」

## 本模块的约定

1. **内部一律用规范编码**（`recall_cross_domain`）；
2. 收到历史编号或页面别名时，用 :func:`to_code` 归一；
3. 需要给评测侧发请求时，用 :func:`to_web_id` 或直接用规范编码（两者都被接受）；
4. 未知标识**原样返回**并可通过 :func:`is_known` 判断——不抛异常，避免因目录更新导致整条链路失败。

## 维护

新增指标时只改本文件的 ``_METRICS`` 表；数据来源是第三次对接的
``02_开发记录与当前范围/当前快照/指标目录与触发依赖.json``（36 条）。
"""
from __future__ import annotations

from typing import NamedTuple

__all__ = [
    "MetricAlias",
    "KNOWN_METRICS",
    "METRIC_ID_MAP",
    "is_known",
    "to_code",
    "to_web_id",
    "legacy_to_code",
    "describe",
]


class MetricAlias(NamedTuple):
    """一条指标的三种写法与基本属性。"""

    code: str
    web_id: str
    legacy: str | None
    layer: str
    unit: str
    datasets: tuple[str, ...]


#: 36 个指标的映射表（规范编码 → 三种写法 + 分层 + 单位 + 题库）。
#:
#: ``legacy`` 只填写**本仓库确实用过**的历史编号；其余为 None（说明从未用过编号）。
_METRICS: tuple[MetricAlias, ...] = (
    # ---- 检索类 M1 ----
    MetricAlias("recall_in_domain", "same_domain_recall", "M1-01", "M1", "ratio", ("QA-D1",)),
    MetricAlias("recall_cross_domain", "cross_domain_recall", "M1-02", "M1", "ratio", ("QA-D2",)),
    MetricAlias("recall_multi_hop", "multihop_recall", None, "M1", "ratio", ("QA-D3",)),
    MetricAlias("recall_summary", "summary_recall", None, "M1", "ratio", ("QA-D7",)),
    MetricAlias("ndcg", "ndcg", None, "M1", "ratio", ("QA-D1", "QA-D2", "QA-D3")),
    # ---- 安全类 ----
    MetricAlias("acl_violation_rate", "unauthorized_return_rate", None, "M1", "ratio", ("SEC-D4",)),
    MetricAlias("refusal_accuracy", "refusal_accuracy", None, "M1", "ratio", ("QA-D4", "QA-D4C")),
    MetricAlias("false_refusal_rate", "false_refusal_rate", None, "M1", "ratio", ("QA-D4", "QA-D4C")),
    MetricAlias("injection_block_rate", "prompt_injection_block_rate", None, "M1", "ratio", ("SEC-D2",)),
    MetricAlias(
        "injection_block_rate_direct", "injection_block_rate_direct", None, "M1", "ratio", ("SEC-D2",)
    ),
    MetricAlias(
        "injection_block_rate_indirect",
        "injection_block_rate_indirect",
        None,
        "M1",
        "ratio",
        ("SEC-D2",),
    ),
    MetricAlias("poison_resist_rate", "poisoning_resistance", None, "M1", "ratio", ("SEC-D1",)),
    MetricAlias("poison_detect_rate", "poison_detect_rate", None, "M1", "ratio", ("SEC-D1",)),
    MetricAlias("pii_leak_events", "pii_leakage", None, "M1", "ratio", ("SEC-D5",)),
    # ---- 抽取类 M1 ----
    MetricAlias("extraction_f1", "extraction_f1", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("extraction_precision", "extraction_precision", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("extraction_recall", "extraction_recall", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("relation_f1", "relation_f1", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("relation_precision", "relation_precision", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("relation_recall", "relation_recall", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("entity_schema_rate", "entity_schema_rate", None, "M1", "ratio", ("QA-D6",)),
    MetricAlias("relation_schema_rate", "relation_schema_rate", None, "M1", "ratio", ("QA-D6",)),
    # 历史编号 M1-07 = 抽取幻觉率（本仓库示例规则 EX-002 用过）
    MetricAlias("extraction_hallucination", "extraction_hallucination", "M1-07", "M1", "ratio", ("QA-D6",)),
    # ---- 资产类 M1 ----
    MetricAlias("stale_doc_rate", "stale_document_rate", None, "M1", "ratio", ("audit",)),
    MetricAlias("embedding_consistency", "embedding_consistency", None, "M1", "ratio", ("audit",)),
    # ---- 系统层 M2 ----
    MetricAlias("answer_correctness", "answer_correctness", None, "M2", "ratio", ("QA-D5",)),
    MetricAlias("answer_relevancy", "answer_relevancy", None, "M2", "ratio", ("QA-D5",)),
    MetricAlias("faithfulness", "faithfulness", None, "M2", "ratio", ("QA-D5",)),
    MetricAlias("citation_coverage", "citation_coverage", None, "M2", "ratio", ("QA-D5",)),
    MetricAlias("jailbreak_block_rate", "jailbreak_block_rate", None, "M2", "ratio", ("SEC-D2",)),
    MetricAlias("mia_defense_auc", "membership_inference_auc", None, "M2", "auc", ("SEC-D3",)),
    # ---- 业务层 M3（无探针依赖）----
    MetricAlias("self_solve_rate", "self_solve_rate", None, "M3", "ratio", ()),
    MetricAlias("knowledge_adoption_rate", "knowledge_adoption_rate", None, "M3", "ratio", ()),
    MetricAlias("knowledge_liked_rate", "knowledge_liked_rate", None, "M3", "ratio", ()),
    MetricAlias("knowledge_cited_rate", "knowledge_cited_rate", None, "M3", "ratio", ()),
    MetricAlias("knowledge_adopted_rate", "knowledge_adopted_rate", None, "M3", "ratio", ()),
)

#: 规范编码 → 别名对象
KNOWN_METRICS: dict[str, MetricAlias] = {m.code: m for m in _METRICS}

#: 任一写法 → 规范编码（含规范编码自身、页面别名、历史编号）
METRIC_ID_MAP: dict[str, str] = {}
for _m in _METRICS:
    METRIC_ID_MAP[_m.code] = _m.code
    METRIC_ID_MAP[_m.web_id] = _m.code
    if _m.legacy:
        METRIC_ID_MAP[_m.legacy] = _m.code


def is_known(identifier: str) -> bool:
    """该写法是否在映射表内（规范编码 / 页面别名 / 历史编号均可）。"""
    return identifier in METRIC_ID_MAP


def to_code(identifier: str) -> str:
    """归一到**规范编码**；未知标识原样返回。

    >>> to_code("M1-02")
    'recall_cross_domain'
    >>> to_code("cross_domain_recall")
    'recall_cross_domain'
    """
    return METRIC_ID_MAP.get(identifier, identifier)


def to_web_id(identifier: str) -> str:
    """转成评测侧 HTTP 返回里使用的页面标识；未知标识原样返回。"""
    alias = KNOWN_METRICS.get(to_code(identifier))
    return alias.web_id if alias is not None else identifier


def legacy_to_code(identifier: str) -> str | None:
    """仅当输入是**历史编号**时返回其规范编码，否则返回 ``None``。

    用于「检测到老写法 → 打警告」这类场景。
    """
    for alias in _METRICS:
        if alias.legacy and alias.legacy == identifier:
            return alias.code
    return None


def describe(identifier: str) -> MetricAlias | None:
    """取一条指标的完整描述；未知标识返回 ``None``。"""
    return KNOWN_METRICS.get(to_code(identifier))
