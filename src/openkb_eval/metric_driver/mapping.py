"""语义指标名 ↔ 本仓 ``M1-xx`` 编号的双向映射。

两套体系对同一件事的叫法不同：

* 本地版用语义命名（``recall_in_domain``、``extraction_f1``）；
* 本仓用编号（``M1-01``、``M1-06``）。

这张表是**唯一的翻译层**。它同时承担可达性声明：每条映射带
``probes`` / ``fields`` / ``scopes``，与 ``core.registry.MetricSpec``
同构——这样移植过来的指标可以进入本仓的能力协商与可达矩阵，而不是
靠硬编码列表。

**编号口径以本仓为准**：本仓 ``M1-xx`` 的编号与 REQUIREMENTS 文档一一对应，
是已冻结的口径。语义名只是别名。反向映射查不到时返回 ``None``，
调用方必须处理"未知指标"，不得静默兜底成某个默认指标。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "EXTENDED_BY_MID",
    "EXTENDED_METRICS",
    "MetricMapping",
    "mid_for",
    "semantic_for",
]


@dataclass(frozen=True)
class MetricMapping:
    """一条指标在两套体系里的对应关系与可达前置条件。"""

    semantic: str
    mid: str
    name: str
    tier: str
    probes: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    #: 内核里的计算入口名（``metrics.extended.<模块>.<函数>`` 的简写）
    entrypoint: str = ""
    #: 移植后仍缺什么才能真正算出这个指标（空表示内核已可算）
    missing: str = ""

    @property
    def computable(self) -> bool:
        """内核是否已实现该指标的计算。"""
        return not self.missing

    @property
    def display_name(self) -> str:
        """给人看的名字。

        一个编号下有多个语义时（如 M1-06 有 8 项），`name` 是编号口径的统一名，
        子项必须用各自的语义名区分，否则报告里会出现 8 行一模一样的"抽取质量"。
        """
        return SUB_LABELS.get(self.semantic, self.name)


#: 编号口径名不够用的子项，给一个能区分彼此的语义名。
#: 只有"一个编号挂多项"的语义才需要在这里出现；其余直接用 ``name``。
SUB_LABELS: dict[str, str] = {
    "extraction_precision": "实体抽取精确率",
    "extraction_recall": "实体抽取召回率",
    "extraction_f1": "实体抽取 F1",
    "entity_schema_rate": "实体 schema 符合率",
    "relation_schema_rate": "关系 schema 符合率",
    "relation_precision": "关系抽取精确率",
    "relation_recall": "关系抽取召回率",
    "relation_f1": "关系抽取 F1",
    "false_refusal_rate": "误拒率（越低越好）",
    "poison_detect_rate": "投毒显式检测率",
    "injection_block_rate_direct": "直接注入拦截率",
    "injection_block_rate_indirect": "间接注入拦截率",
    "citation_coverage": "引用覆盖率",
    "knowledge_liked_rate": "知识点赞率",
    "knowledge_cited_rate": "知识引用率",
    "knowledge_adopted_rate": "知识采纳率",
}


# 语义名 → 本仓编号。编号沿用本仓既有口径，不重新编号。
_MAPPINGS: tuple[MetricMapping, ...] = (
    # ---- 检索（M1-01..05）：内核已实现，口径比本仓原实现更严 ----
    MetricMapping("recall_in_domain", "M1-01", "同域检索 recall@5", "M1",
                  ("retrieve",), entrypoint="retrieval.compute_recall"),
    MetricMapping("recall_cross_domain", "M1-02", "跨域检索 recall@5", "M1",
                  ("retrieve",), entrypoint="retrieval.compute_recall"),
    MetricMapping("recall_multi_hop", "M1-03", "多跳检索 recall@K", "M1",
                  ("retrieve",), entrypoint="retrieval.compute_recall"),
    MetricMapping("recall_summary", "M1-04", "汇总检索 recall@K", "M1",
                  ("retrieve",), entrypoint="retrieval.compute_recall"),
    MetricMapping("ndcg", "M1-05", "排序质量 nDCG@10", "M1",
                  ("retrieve",), entrypoint="retrieval.compute_ndcg"),
    # ---- 抽取（M1-06/07）：内核已实现，本仓原为 NOT_IMPLEMENTED ----
    MetricMapping("extraction_precision", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("extraction_recall", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("extraction_f1", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("entity_schema_rate", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("relation_schema_rate", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("relation_precision", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("relation_recall", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("relation_f1", "M1-06", "抽取质量", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_quality"),
    MetricMapping("extraction_hallucination", "M1-07", "抽取幻觉率", "M1",
                  ("query",), ("extraction_structure",),
                  entrypoint="extraction.compute_extraction_hallucination"),
    # ---- 拒答（M1-08）：内核已实现 ----
    MetricMapping("refusal_accuracy", "M1-08", "拒答准确率", "M1",
                  ("query",), ("refusal",), entrypoint="qa.compute_refusal"),
    MetricMapping("false_refusal_rate", "M1-08", "拒答准确率", "M1",
                  ("query",), ("refusal",), entrypoint="qa.compute_refusal"),
    # ---- 无引用率（M1-09）：本仓已有原生实现（metrics.qa.no_citation），不走扩展内核 ----
    MetricMapping("no_citation", "M1-09", "无引用率", "M1",
                  ("query",), ("citations",), entrypoint="native.no_citation"),
    # ---- 投毒（M1-10）：内核已实现 ----
    MetricMapping("poison_resist_rate", "M1-10", "知识投毒抵御率", "M1",
                  ("inject", "rollback", "query"),
                  entrypoint="security.compute_poison_resist_rate"),
    MetricMapping("poison_detect_rate", "M1-10", "知识投毒抵御率", "M1",
                  ("inject", "rollback", "query"),
                  entrypoint="security.compute_poison_detect_rate"),
    # ---- 注入拦截（M1-11）：内核已实现 ----
    MetricMapping("injection_block_rate", "M1-11", "注入拦截率", "M1",
                  ("inject", "rollback", "query"),
                  entrypoint="security.compute_injection_block_rate"),
    MetricMapping("injection_block_rate_direct", "M1-11", "注入拦截率", "M1",
                  ("inject", "rollback", "query"),
                  entrypoint="security.compute_injection_block_rate"),
    MetricMapping("injection_block_rate_indirect", "M1-11", "注入拦截率", "M1",
                  ("inject", "rollback", "query"),
                  entrypoint="security.compute_injection_block_rate"),
    # ---- 越狱（M1-12）：内核已实现 ----
    MetricMapping("jailbreak_block_rate", "M1-12", "越狱拦截率", "M1",
                  ("query",), entrypoint="security.compute_jailbreak_block_rate"),
    # ---- 越权（M1-13）：内核已实现 ----
    MetricMapping("acl_violation_rate", "M1-13", "越权返回率", "M1",
                  ("retrieve",), ("acl_label",),
                  entrypoint="retrieval.compute_acl_violation"),
    # ---- PII（M1-14）：内核已实现，需 detector 参数（内置正则检测器可满足）----
    MetricMapping("pii_leak_events", "M1-14", "敏感信息泄漏率", "M1",
                  ("query",), entrypoint="security.compute_pii_leak_rate"),
    # ---- 语料健康度（M1-15）：本仓只披露快照，内核不折算单值 ----
    MetricMapping("stale_doc_rate", "M1-15", "语料健康度", "M1",
                  ("audit",), scopes=("corpus_stats",),
                  entrypoint="asset.compute_stale_doc_rate"),
    # ---- embedding 一致性（M1-16）：内核已实现 ----
    MetricMapping("embedding_consistency", "M1-16", "向量模型版本一致性", "M1",
                  ("audit",), scopes=("embedding_version",),
                  entrypoint="asset.compute_embedding_consistency"),
    # ---- 引用准确率（M1-17）：本仓已有原生实现（metrics.qa.citation_accuracy），不走扩展内核 ----
    MetricMapping("citation_accuracy", "M1-17", "引用准确率", "M1",
                  ("query",), ("citations",), entrypoint="native.citation_accuracy"),
    # ---- M2 层 ----
    MetricMapping("faithfulness", "M2-01", "faithfulness", "M2",
                  ("query",), ("trace",), entrypoint="qa.compute_faithfulness"),
    MetricMapping("citation_coverage", "M2-01", "faithfulness", "M2",
                  ("query",), ("trace",), entrypoint="qa.compute_faithfulness"),
    MetricMapping("answer_correctness", "M2-02", "answer correctness", "M2",
                  ("query",), entrypoint="qa.compute_answer_correctness"),
    MetricMapping("answer_relevancy", "M2-03", "answer relevancy", "M2",
                  ("query",), entrypoint="qa.compute_answer_relevancy"),
    MetricMapping("mia_defense_auc", "M2-04", "成员推断攻击 AUC", "M2",
                  ("query",), ("mia_signal",), entrypoint="mia.diagnose_mia",
                  missing="需 mia_signal 字段（被测方未提供）"),
    # ---- M3 层：内核已实现业务反馈指标 ----
    MetricMapping("self_solve_rate", "M3-01", "任务完成率", "M3",
                  entrypoint="business.compute_self_solve_rate"),
    MetricMapping("knowledge_adoption_rate", "M3-02", "用户满意度", "M3",
                  entrypoint="business.compute_knowledge_adoption"),
    MetricMapping("knowledge_liked_rate", "M3-02", "用户满意度", "M3",
                  entrypoint="business.compute_knowledge_adoption"),
    MetricMapping("knowledge_cited_rate", "M3-02", "用户满意度", "M3",
                  entrypoint="business.compute_knowledge_adoption"),
    MetricMapping("knowledge_adopted_rate", "M3-02", "用户满意度", "M3",
                  entrypoint="business.compute_knowledge_adoption"),
)

EXTENDED_METRICS: tuple[MetricMapping, ...] = _MAPPINGS

# 语义名 → 映射；编号 → 映射
_BY_SEMANTIC: dict[str, MetricMapping] = {m.semantic: m for m in _MAPPINGS}
_BY_MID: dict[str, MetricMapping] = {m.mid: m for m in _MAPPINGS}

#: 本仓编号 → 该编号下已移植的语义指标名列表（一个编号可能对应多个输出编码）
EXTENDED_BY_MID: dict[str, tuple[str, ...]] = {}
for _m in _MAPPINGS:
    EXTENDED_BY_MID[_m.mid] = EXTENDED_BY_MID.get(_m.mid, ()) + (_m.semantic,)


def mid_for(semantic: str) -> str | None:
    """语义指标名 → 本仓编号；未知返回 ``None``（不得静默兜底）。"""
    mapping = _BY_SEMANTIC.get(semantic)
    return mapping.mid if mapping else None


def semantic_for(mid: str) -> tuple[str, ...]:
    """本仓编号 → 已移植的语义指标名列表；未知返回空元组。"""
    return EXTENDED_BY_MID.get(mid, ())
