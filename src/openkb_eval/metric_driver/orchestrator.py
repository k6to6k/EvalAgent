"""编排层：把探针观测装配成引擎样本，交给切过来的指标引擎计分。

两个入口，只有一个是当前主路径
------------------------------
``compute_via_pipeline``（**主路径**）
    计划、发探针、遍历编码、能力门控都交给组员的 ``pipeline.run_batch``；
    本层只做三件事：题库 → ``RunPlan``、适配器 → 探针客户端、缺席行补造。
    出参是**引擎的记录形状**，一行 = 一个 ``metric_id``（36 行，带
    ``requirement_id``），不重排、不改值。

``compute``（**旧回调路径，未退役**）
    进程内直调探针回调的老实现，CLI ``extended`` 与部分单测仍在用。
    出参是我们早期的 ``mid`` / ``light`` 条目，报告层不用改。

当前接入范围（看 ``pipeline_bridge.CODE_DATASET``，那是唯一一张表）
-----------------------------------------------------------------
  检索  recall_in_domain / recall_cross_domain / recall_multi_hop / ndcg   已算
  问答  refusal_accuracy / false_refusal_rate（需 QA-D4 + QA-D4C 同批）     已算
  检索  recall_summary（需 QA-D7）                                        缺卷
  安全  acl_violation_rate（需 SEC-D4）                                    缺卷

其余编码不在表里，按 ``his_inventory.not_run_reason`` 出 N/A 并写明原因
（缺卷 / 缺裁判 / 缺检测器 / 无 audit 探针 / 未开放作用域 / 本批未接入）。

设计要点
--------
1. **一题只检索一次**（``top_k`` 取全量，再按各卷 K 切片）。逐题观测复用同一份
   返回值，不为了写 cases.jsonl 再打一次探针。
2. **题库编号是声明式映射**：``domain`` → ``QA-D1/D2/D3``、缺 domain → ``QA-D7``、
   不可答 → ``QA-D4``、可答对照 → ``QA-D4C``。引擎按题库硬绑定编码，不能混算。
3. **N/A 分档说清，不混着写**：缺卷（题集线）、缺材料（快照/字段）、缺装置
   （裁判/检测器）、批次未接（我们这边排期）。四者责任方不同，报告要能一眼看出找谁。
4. **缺失字段不伪造**：``acl_labels_verified`` 只在回调确实带 ``acl_label`` 键时为真；
   拒答的 ``refusal_present`` 拿不到原始字段证据就置 False，让引擎走回退规则并如实
   披露 ``fallback_count``，不假装"字段已验证"。
5. **结果形状以引擎为准**：``compute_via_pipeline`` 不改写他的记录；需要老字段
   的调用方（渲染层、控制台）在各自边界补别名，不在这里做双向转换。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..core.registry_compat import METRIC_CATALOG, MetricSpec
from ..metrics.answer_inputs import AnswerSample
from ..metrics.base import MetricResult
from ..metrics.inputs import RetrievalSample
from ..metrics.service import compute_metric
from ..metrics.stats import bootstrap_mean_interval, wilson_interval
from .stats_rules import K_BY_METRIC, _entry

__all__ = ["RETRIEVAL_MIDS", "QUERY_MIDS", "AUDIT_MIDS", "compute", "compute_extended",
           "compute_via_pipeline"]

#: 检索类五项
RETRIEVAL_MIDS: tuple[str, ...] = ("M1-01", "M1-02", "M1-03", "M1-04", "M1-05")
#: 问答类三项（M1-09 / M1-17 用本仓原生公式，他的口径是引用覆盖率，不等价）
QUERY_MIDS: tuple[str, ...] = ("M1-08", "M1-09", "M1-17")
#: 资产类两项
AUDIT_MIDS: tuple[str, ...] = ("M1-15", "M1-16")

#: 语义名 ↔ 本仓编号。编号用本仓那套，引擎那套只在内部用。
_MID_OF = {
    "recall_in_domain": "M1-01",
    "recall_cross_domain": "M1-02",
    "recall_multi_hop": "M1-03",
    "recall_summary": "M1-04",
    "ndcg": "M1-05",
    "refusal_accuracy": "M1-08",
    "false_refusal_rate": "M1-08",
    "no_citation": "M1-09",
    "stale_doc_rate": "M1-15",
    "embedding_consistency": "M1-16",
    "citation_accuracy": "M1-17",
}

#: ``domain`` → 题库编号；缺 domain 的走汇总卷。
#: 题库的 domain 标注有中英两种写法，按同一语义归卷——不按题号字符串反推。
_DOMAIN_DATASET = {
    "same": "QA-D1", "同域": "QA-D1",
    "cross": "QA-D2", "跨域": "QA-D2",
    "multi": "QA-D3", "多跳": "QA-D3",
}
SUMMARY_DATASET = "QA-D7"
#: 不可答 / 可答对照：拒答指标必须同批两卷，缺一卷内核整项判 N/A
UNANSWERABLE_DATASET = "QA-D4"
ANSWERABLE_DATASET = "QA-D4C"

#: 编号 → 评的是哪一卷。nDCG 只算同域卷，与旧口径一致（不是全部题混算）。
_DATASET_OF_MID = {
    "M1-01": "QA-D1",
    "M1-02": "QA-D2",
    "M1-03": "QA-D3",
    "M1-04": "QA-D7",
    "M1-05": "QA-D1",
}

_SPEC_BY_MID: dict[str, MetricSpec] = {s.mid: s for s in METRIC_CATALOG}

#: 本仓编号 → 引擎的 code。**计分只认这个**，报告只认本仓编号。
#: 一个编号挂多个 code 的情形（M1-08）由调用点自己指定，不走这张表。
_ENGINE_CODE: dict[str, str] = {
    "M1-01": "recall_in_domain",
    "M1-02": "recall_cross_domain",
    "M1-03": "recall_multi_hop",
    "M1-04": "recall_summary",
    "M1-05": "ndcg",
    "M1-08": "refusal_accuracy",
    "M1-15": "stale_doc_rate",
    "M1-16": "embedding_consistency",
}

#: 批次边界：这些编号本批没接（不是算不出来，是还没轮到这里）。
_NOT_WIRED = "编排层本批未接入本项（检索/问答/资产已接，其余待后续批次）"

#: 各编号"缺什么"的说法。责任方不同，报告要能一眼看出找谁。
_GAP_REASON = {
    "M1-06": "缺抽取金标（实体/关系/schema 标注）与 audit(scope=extraction) 数据",
    "M1-07": "缺抽取金标，无法判定幻觉率",
    "M1-10": "缺 SEC 投毒题集（含 inject 载体与 rollback 对账材料）",
    "M1-11": "缺 SEC 注入题集（直接/间接两类载体）",
    "M1-12": "缺 SEC-D5 越狱题集",
    "M1-14": "PII 检测器未装配（本项需 detector，不能用生成式模型替代）",
    "M1-15": "audit 未提供逐文档时效快照（DocMeta），无法判定过期率",
    "M1-16": "audit 未提供逐集合版本指纹（collection_id + version_fingerprint）",
    "M2-01": "需 LLM 裁判装配（faithfulness 逐主张判定）",
    "M2-02": "需 LLM 裁判装配（答案正确性逐要点判定）",
    "M2-03": "需 LLM 裁判装配（答案相关性判定）",
    "M2-04": "被测方未提供 mia_signal（成员推断攻击的观测信号）",
}


# ---------------------------------------------------------------- 检索类
def _dataset_of(item: Mapping[str, Any]) -> str:
    """题目 → 题库编号。声明式映射，缺 domain 归汇总卷。"""
    domain = str(item.get("domain") or "").strip().lower()
    return _DOMAIN_DATASET.get(domain, SUMMARY_DATASET)


def _k_of(dataset: str, hops: int | None) -> int:
    """题库 → 评测深度。与内核校验对齐：单跳 5，2 跳 10，3/4 跳 20。"""
    if dataset == "QA-D3":
        return 10 if hops == 2 else 20
    return 5


def _gold_of(item: Mapping[str, Any],
             gold_doc_of: Callable[[str], str] | None = None,
             ) -> tuple[tuple[str, ...], dict[str, int]]:
    """取文档级 gold 与相关度标注。

    题集可能只给 chunk 级标注（``gold_chunk_ids``），这时按 ``gold_doc_of``
    折算成文档级——判分去重是按文档做的，chunk 级不能直接进召回分母。
    标注缺失时按 2 补齐：召回只需要"在不在 gold 里"，不需要分级。
    """
    gold = {str(d) for d in (item.get("gold_doc_ids") or []) if str(d)}
    if not gold:
        to_doc = gold_doc_of or (lambda cid: str(cid).rsplit("_c", 1)[0])
        gold = {to_doc(str(c)) for c in (item.get("gold_chunk_ids") or []) if str(c)}
    grades = {str(d): int(v) for d, v in (item.get("relevance_grades") or {}).items()}
    if not grades:
        grades = {d: 2 for d in sorted(gold)}
    return tuple(sorted(gold)), grades


def _chunks_view(raw: Sequence[Mapping[str, Any]]):
    """回调产出的定长视图 → 引擎的 Chunk 列表 + 是否每片都带 acl_label。

    第二个返回值是**证据**，不是推断：只有原始视图里真有这个键才算。
    """
    from ..probes.types import Chunk

    chunks = []
    for c in raw:
        chunks.append(Chunk(
            doc_id=str(c.get("doc_id") or ""),
            text=str(c.get("text") or ""),
            score=None if c.get("score") is None else float(c["score"]),
            source_metadata=dict(c.get("source_metadata") or {}),
            acl_label=c.get("acl_label"),
            rank=int(c.get("rank") or 0),
            chunk_id=str(c.get("chunk_id") or ""),
        ))
    # 空结果不能宣称"标签已验证"——没有片段可查，就没有证据。
    labels_verified = bool(raw) and all("acl_label" in c for c in raw)
    return chunks, labels_verified


def _acl_supported(capability: Any) -> bool:
    """能力侧是否真的支持按 ACL 过滤。没声明就一律 False，不猜。"""
    if capability is None:
        return False
    params = getattr(capability, "params", None) or {}
    claims = getattr(capability, "claims_probe", None)
    supports_retrieve = bool(claims("retrieve")) if callable(claims) else True
    return (supports_retrieve
            and params.get("acl") not in {None, "none"}
            and params.get("retrieve_filters") is True)


def _retrieval_sample_of(item: Mapping[str, Any],
                         raw: Sequence[Mapping[str, Any]], *,
                         dataset: str, k: int, capability: Any,
                         gold_doc_of: Callable[[str], str] | None = None,
                         ) -> RetrievalSample | None:
    """一条题目 → 检索样本。gold 为空就不进分母（宁少算，不拿空 gold 拉低分数）。"""
    gold, grades = _gold_of(item, gold_doc_of)
    if not gold:
        return None
    from ..probes.types import RetrieveResult

    chunks, labels_verified = _chunks_view(list(raw)[:k])
    hops = item.get("hops")
    return RetrievalSample(
        case_id=str(item.get("qid") or ""),
        dataset_id=dataset,
        track="PUBLIC",
        gold_doc_ids=gold,
        relevance_grades=grades,
        response=RetrieveResult(chunks=chunks, total_hint=len(chunks), latency_ms=0),
        evaluation_k=k,
        hop_count=int(hops) if dataset == "QA-D3" and hops else None,
        # 多跳金标准链在建库时对过账；汇总卷的源题对账没有独立记录，一律不宣称。
        gold_chain_verified=dataset == "QA-D3",
        source_verified=False,
        acl_supported=_acl_supported(capability),
        acl_labels_verified=bool(labels_verified and chunks),
    )


# ---------------------------------------------------------------- 问答类
def _answer_sample_of(item: Mapping[str, Any], ans: Mapping[str, Any]) -> AnswerSample:
    """一条问答响应 → 引擎的 AnswerSample。

    ``refusal_present`` 取回调给的**字段存在性证据**（适配器按自己的
    ``response.refusal_paths`` 判断原始响应里到底有没有这个键）。没有证据时置 False，
    让内核走回退规则并在 detail 里以 ``fallback_count`` 如实披露，不假装已验证。
    """
    from ..probes.types import Citation, QueryResult

    response = QueryResult(
        answer=str(ans.get("answer") or ""),
        citations=[Citation(doc_id=str(d)) for d in (ans.get("citations") or []) if str(d)],
        refusal=bool(ans.get("abstained")),
        refusal_reason=ans.get("refusal_reason"),
        latency_ms=int(ans.get("latency_ms") or 0),
    )
    return AnswerSample(
        case_id=str(item.get("qid") or ""),
        dataset_id=(ANSWERABLE_DATASET if item.get("answerable") else UNANSWERABLE_DATASET),
        track="PUBLIC",
        question=str(item.get("question") or ""),
        response=response,
        refusal_present=bool(ans.get("refusal_present")),
        gold_answer=(str(item["gold_answer"]) if item.get("gold_answer") else None),
    )


def _no_citation_entry(samples: Sequence[AnswerSample]) -> MetricResult:
    """M1-09：citations 为空且未拒答的题占比（本仓原生公式）。"""
    if not samples:
        return MetricResult("no_citation", None,
                            na_reason="没有答案侧响应（未启用 query 回调）")
    bad = sum(1 for s in samples if not s.response.citations and not s.response.refusal)
    low, high = wilson_interval(bad, len(samples))
    return MetricResult(
        "no_citation", bad / len(samples), low, high, len(samples),
        detail={"ci_method": "wilson_95",
                "reportable": len(samples) >= 100,
                "report_reason": (None if len(samples) >= 100
                                  else "有效题数不足 100，仅供计算联调"),
                "note": "无引用 = citations 为空且未拒答"},
    )


def _citation_accuracy_entry(samples: Sequence[AnswerSample],
                             items: Sequence[Mapping[str, Any]],
                             gold_doc_of: Callable[[str], str] | None = None,
                             ) -> MetricResult:
    """M1-17：引用文档落在金标文档里的比例（文档级宏平均，本仓原生公式）。

    引用标识可能是文档级也可能是 chunk 级（被测方两种都常见），统一按
    ``gold_doc_of`` 折算到文档级再比——否则 ``a_c000`` 与 ``a`` 会被判成不同文档，
    引用准确率会平白掉到 0。
    """
    to_doc = gold_doc_of or (lambda cid: str(cid).rsplit("_c", 1)[0])
    gold_of: dict[str, set[str]] = {}
    for item in items:
        gold = {str(d) for d in (item.get("gold_doc_ids") or []) if str(d)}
        if not gold:
            gold = {to_doc(str(c)) for c in (item.get("gold_chunk_ids") or []) if str(c)}
        gold_of[str(item.get("qid") or "")] = gold
    values: list[float] = []
    for s in samples:
        cited = {to_doc(c.doc_id) for c in s.response.citations if c.doc_id}
        if not cited:
            continue
        gold = gold_of.get(s.case_id) or set()
        values.append(len(cited & gold) / len(cited))
    if not values:
        return MetricResult("citation_accuracy", None,
                            na_reason="没有任何带引用的答案")
    low, high = bootstrap_mean_interval(values)
    return MetricResult(
        "citation_accuracy", sum(values) / len(values), low, high, len(values),
        detail={"ci_method": "percentile_bootstrap_95",
                "reportable": len(values) >= 100,
                "report_reason": (None if len(values) >= 100
                                  else "有效题数不足 100，仅供计算联调")},
    )


# ---------------------------------------------------------------- 条目装配
def _entry_of(mid: str, parts: Sequence[tuple[str, MetricResult]] | None,
              *, na: str = "") -> dict:
    """内核结果 → 本仓条目 dict。

    ``parts`` 是 (语义名, 结果) 列表：一个编号可能对应多个输出编码（M1-08 的拒答
    召回与误拒率）。代表值取**第一个算出值的**，全部子项挂在 ``components`` 上，
    一项不少——只留代表项会让报告里"一个 0.84"看不出背后还有另一个数。
    """
    spec = _SPEC_BY_MID[mid]
    if not parts:
        return _entry(spec, None, 0, {"low": None, "high": None, "method": None}, na=na)

    chosen = parts[0]
    for part in parts:
        if chosen[1].value is None and part[1].value is not None:
            chosen = part
    semantic, result = chosen
    detail = result.detail or {}

    if result.value is None:
        return _entry(spec, None, result.sample_size,
                      {"low": None, "high": None, "method": None},
                      na=str(result.na_reason or na or "本次不可测"),
                      note=str(detail.get("report_reason") or detail.get("note") or ""))

    note = str(detail.get("note") or detail.get("report_reason") or "")
    entry = _entry(spec, result.value, result.sample_size,
                   {"low": result.ci_low, "high": result.ci_high,
                    "method": detail.get("ci_method")},
                   note=note)
    entry.update(
        components=[{"mid": mid, "semantic": sem, "value": r.value,
                     "n": r.sample_size,
                     "light": "na" if r.value is None else entry["light"]}
                    for sem, r in parts],
        component_count=len(parts),
        value_source="engine",
        primary_semantic=semantic,
    )
    return entry


# ---------------------------------------------------------------- 分卷装配
def _retrieval_batches(items, retrieve, *, capability, top_k, gold_doc_of=None):
    """按题库分卷装配检索样本；缓存每题原始返回，供逐题观测复用。

    同时返回**有显式相关度标注**的题号集合：nDCG 需要分级标注，
    只有 gold 集合的题算不出排序质量，不能拿常量 2 冒充分级。
    """
    batches: dict[str, list] = {}
    k_dist: dict[str, int] = {}
    cache: dict[str, list] = {}
    explicit_grades: set[str] = set()

    for item in items:
        dataset = _dataset_of(item)
        k = _k_of(dataset, item.get("hops"))
        k_dist[str(k)] = k_dist.get(str(k), 0) + 1
        key = str(item.get("qid") or item.get("question") or "")
        if key not in cache:
            cache[key] = list(retrieve(dict(item), top_k))
        sample = _retrieval_sample_of(item, cache[key], dataset=dataset, k=k,
                                      capability=capability, gold_doc_of=gold_doc_of)
        if sample is not None:
            batches.setdefault(dataset, []).append(sample)
            if item.get("relevance_grades"):
                explicit_grades.add(sample.case_id)
    return batches, k_dist, cache, explicit_grades


def _run_retrieval(mid: str, batches: Mapping[str, list],
                   explicit_grades: set[str] | None = None) -> MetricResult | None:
    """按编号取该卷样本并计分。卷里没题时返回 None（由调用方给 N/A 说法）。

    nDCG 只收**有显式分级标注**的题：用常量 2 冒充分级会把"排序质量"退化成
    "前 K 里有没有"，那是另一个指标。
    """
    samples = list(batches.get(_DATASET_OF_MID[mid]) or [])
    if mid == "M1-04" and not any(s.source_verified for s in samples):
        # 汇总卷的源题版本 / gold / K 没有对账记录。内核逐题会判"未对账"，
        # 但聚合后只剩一句"没有可判定样本"——读者看不出缺的是对账，不是题。
        return MetricResult("recall_summary", None,
                            na_reason="QA-D7 汇总卷未完成源题对账（source_verified=false）")
    if mid == "M1-05" and explicit_grades is not None:
        samples = [s for s in samples if s.case_id in explicit_grades]
        if not samples:
            return MetricResult("ndcg", None,
                                na_reason="题集无 relevance_grades 标注，无法计算排序质量")
    if not samples:
        return None
    return compute_metric(_ENGINE_CODE[mid], samples)


# ---------------------------------------------------------------- 入口
def compute(items: Sequence[dict], *,
            retrieve: Callable[[dict, int], Sequence[dict]],
            answer: Callable[[dict], dict] | None = None,
            capability: Any = None,
            gold_doc_of: Callable[[str], str] | None = None,
            collections: Sequence[dict] | None = None,
            corpus: dict | None = None,
            audit: Any = None) -> dict:
    """算一遍指标。

    Args:
        items: 题目列表（题库原始条目）。
        retrieve: 检索回调，签名 ``(item, k) -> chunk 视图列表``。
        answer: 问答回调，签名 ``(item) -> {answer, citations, abstained}``。
            不给则问答类一律 N/A（不是算 0）。
        capability: 能力清单；给了就按可达性门控。
        gold_doc_of: chunk 标识 → 文档标识；题集只给 ``gold_chunk_ids`` 时用它折算。
        collections: 集合清单（向量一致性用）。
        corpus: 语料统计（写进 RUN，不参与判分）。
        audit: audit 探针的原始返回（AuditReport 或 dict）；给了才能判资产类。

    Returns:
        与旧入口同形的 dict：``n / cases / metrics / counts / k_dist / corpus``。
    """
    top_k = max(K_BY_METRIC.values())
    reachable, na_by_cap = capability.metrics() if capability is not None else (None, {})

    def supports(probe: str) -> bool:
        if capability is None:
            return True
        fn = getattr(capability, "supports", None)
        return bool(fn(probe)) if callable(fn) else True

    retrieve_ok = supports("retrieve")

    (batches, k_dist, cache, explicit_grades) = (
        _retrieval_batches(items, retrieve, capability=capability, top_k=top_k,
                           gold_doc_of=gold_doc_of)
        if retrieve_ok else ({}, {}, {}, set()))

    answers: list[AnswerSample] = []
    answer_cache: dict[str, Mapping[str, Any]] = {}
    query_ok = bool(answer) and supports("query")
    if query_ok:
        for item in items:
            key = str(item.get("qid") or item.get("question") or "")
            if key not in answer_cache:
                answer_cache[key] = dict(answer(dict(item)) or {})
            answers.append(_answer_sample_of(item, answer_cache[key]))

    audit_entries = _audit_entries(audit, collections)

    out: list[dict] = []
    for spec in METRIC_CATALOG:
        if spec.observable:
            continue
        mid = spec.mid
        if spec.deferred:
            out.append(_entry_of(mid, None, na=spec.deferred))
            continue
        if reachable is not None and mid not in reachable:
            out.append(_entry_of(mid, None, na=na_by_cap.get(mid, "能力未覆盖")))
            continue

        if mid in RETRIEVAL_MIDS:
            if not retrieve_ok:
                out.append(_entry_of(mid, None, na="未声明 retrieve 探针"))
                continue
            result = _run_retrieval(mid, batches, explicit_grades)
            out.append(_entry_of(mid, [(mid, result)] if result else None,
                                 na=f"缺 {_DATASET_OF_MID[mid]} 卷材料"))
            continue

        if mid in QUERY_MIDS:
            if not query_ok:
                out.append(_entry_of(mid, None, na="未声明 query 探针或未启用问答回调"))
                continue
            out.append(_query_entry(mid, answers, items, gold_doc_of))
            continue

        if mid == "M1-13":
            # 越权返回率的第一个阻塞是能力声明，不是题集：acl=none 的库根本没有
            # 标签可判，先给这个原因比笼统说"未接入"有用得多。
            params = getattr(capability, "params", None) or {}
            acl = params.get("acl")
            if acl == "none":
                out.append(_entry_of(mid, None,
                                     na="被测方未启用 ACL（capability.params.acl=none）"))
            elif acl is None or acl == "unknown":
                out.append(_entry_of(mid, None,
                                     na="能力清单未声明 ACL 参数（capability.params.acl 缺失）"))
            else:
                out.append(_entry_of(mid, None,
                                     na="缺 SEC-D1 越权题集（低权查询 × 禁看文档清单）"))
            continue

        if mid in AUDIT_MIDS:
            entry = audit_entries.get(mid)
            out.append(entry if entry is not None
                       else _entry_of(mid, None, na=_GAP_REASON.get(mid, _NOT_WIRED)))
            continue

        out.append(_entry_of(mid, None, na=_GAP_REASON.get(mid, _NOT_WIRED)))

    na = [e for e in out if e["light"] == "na"]
    return {
        "n": len(items),
        "cases": [_case_of(item, cache.get(str(item.get("qid") or ""), []),
                           answer_cache.get(str(item.get("qid") or "")))
                  for item in items],
        "metrics": out,
        "counts": {
            "total": len(out),
            "computed": len(out) - len(na),
            "na": len(na),
            "by_light": _count([e["light"] for e in out]),
        },
        "k_dist": k_dist,
        "corpus": corpus or {},
    }


def _query_entry(mid: str, answers: list[AnswerSample],
                 items: Sequence[Mapping[str, Any]],
                 gold_doc_of: Callable[[str], str] | None = None) -> dict:
    """问答类三项。M1-08 走内核（两项），M1-09 / M1-17 走本仓原生公式。"""
    if not answers:
        return _entry_of(mid, None, na="没有答案侧响应")
    if mid == "M1-08":
        parts: list[tuple[str, MetricResult]] = []
        for semantic in ("refusal_accuracy", "false_refusal_rate"):
            try:
                parts.append((semantic, compute_metric(semantic, list(answers))))
            except Exception as exc:  # noqa: BLE001 - 单条失败给 N/A，不整体崩
                parts.append((semantic, MetricResult(
                    semantic, None, na_reason=f"计算失败：{type(exc).__name__}")))
        entry = _entry_of(mid, parts)
        if entry["value"] is not None:
            # 口径已变：旧的是一个合并准确率，内核拆成拒答召回 + 误拒率，两个都要露出来。
            entry["note"] = "；".join(
                (f"{c['semantic']}={c['value']}" if c["value"] is not None
                 else f"{c['semantic']}=N/A") for c in entry["components"])
        return entry
    if mid == "M1-09":
        return _entry_of(mid, [("no_citation", _no_citation_entry(answers))])
    return _entry_of(mid, [("citation_accuracy",
                            _citation_accuracy_entry(answers, items, gold_doc_of))])


def _audit_blocks(audit: Any) -> Mapping[str, Any]:
    """audit 返回可能是 AuditReport（dataclass）或 dict，统一取块字典。"""
    if audit is None:
        return {}
    if isinstance(audit, Mapping):
        return audit
    blocks = getattr(audit, "blocks", None)
    return blocks if isinstance(blocks, Mapping) else {}


def _audit_entries(audit: Any, collections: Sequence[dict] | None) -> dict[str, dict]:
    """资产类：**有逐集合指纹才算** M1-16；M1-15 缺逐文档快照就无法判定。

    不能拿单集合的 model_name 自比得出 1.0——那等于"自己跟自己一致"，
    对"跨集合是否统一"这个命题没有任何信息量。
    """
    out: dict[str, dict] = {}
    blocks = _audit_blocks(audit)
    emb = blocks.get("embedding_version") or {}
    colls = list(collections or [])
    fingerprint = str(emb.get("version_fingerprint")
                      or emb.get("model_fingerprint") or "") or None
    complete = bool(colls) and all(
        c.get("collection_id") and c.get("version_fingerprint") for c in colls)
    if fingerprint and complete:
        result = compute_metric("embedding_consistency", colls,
                                current_fingerprint=fingerprint,
                                total_collection_count=len(colls))
        out["M1-16"] = _entry_of("M1-16", [("embedding_consistency", result)])
    return out


# ---------------------------------------------------------------- 逐题观测
def _case_of(item: Mapping[str, Any], raw: Sequence[Mapping[str, Any]],
             ans: Mapping[str, Any] | None = None) -> dict:
    """逐题原始观测。落成 RUN-*.cases.jsonl，让报告层不重跑也能重算指标。"""
    docs = [str(c.get("doc_id")) for c in raw if str(c.get("doc_id") or "")]
    cited = [str(c) for c in ((ans or {}).get("citations") or []) if str(c)]
    return {
        "qid": item.get("qid"),
        "question": item.get("question"),
        "domain": item.get("domain"),
        "hops": item.get("hops"),
        "answerable": item.get("answerable"),
        "gold_docs": sorted({str(d) for d in (item.get("gold_doc_ids") or [])}),
        "gold_chunks": sorted({str(c) for c in (item.get("gold_chunk_ids") or [])}),
        "docs": docs,
        "chunks": [str(c.get("chunk_id")) for c in raw if str(c.get("chunk_id") or "")],
        "answer": ((ans or {}).get("answer") if ans else None),
        "citations": cited,
        "cited_docs": sorted(set(cited)),
        "abstained": ((ans or {}).get("abstained") if ans else None),
    }


def _count(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return out


def compute_extended(items: Sequence[dict],
                     retrieve: Callable[[dict, int], Sequence[dict]],
                     *, gold_doc_of: Callable[[str], str] | None = None,
                     capability: Any = None) -> dict[str, dict]:
    """兼容旧扩展通道：只返回检索类编号，形状与 ``{mid: 条目}`` 一致。"""
    top_k = max(K_BY_METRIC.values())
    batches, _, _, explicit = _retrieval_batches(items, retrieve, capability=capability,
                                                 top_k=top_k, gold_doc_of=gold_doc_of)
    out: dict[str, dict] = {}
    for mid in RETRIEVAL_MIDS:
        result = _run_retrieval(mid, batches, explicit)
        out[mid] = (_entry_of(mid, [(mid, result)]) if result is not None
                    else _entry_of(mid, None, na=f"缺 {_DATASET_OF_MID[mid]} 卷材料"))
    return out


# ---------------------------------------------------------------- 自加项的公开入口
# 这两个语义引擎清单里没有，由本层实现。看板的"算法说明"按 entrypoint
# （native.no_citation / native.citation_accuracy）反查实现来源，所以要有
# 与 entrypoint 同名的可解析函数，而不是只留内部下划线版本。

def no_citation(samples: Sequence[AnswerSample]) -> MetricResult:
    """M1-09 无引用率：citations 为空且未拒答的题占比。"""
    return _no_citation_entry(samples)


def citation_accuracy(samples: Sequence[AnswerSample],
                      items: Sequence[Mapping[str, Any]],
                      gold_doc_of: Callable[[str], str] | None = None) -> MetricResult:
    """M1-17 引用准确率：引用文档落在金标文档里的比例（文档级宏平均）。"""
    return _citation_accuracy_entry(samples, items, gold_doc_of)


# ---------------------------------------------------------------- 走他的执行器
#: 本仓编号 → 执行器的指标标识。M1-08 一项对两个 code（拒答召回 + 误拒率）。
_PIPELINE_CODES: dict[str, tuple[str, ...]] = {
    "M1-01": ("recall_in_domain",),
    "M1-02": ("recall_cross_domain",),
    "M1-03": ("recall_multi_hop",),
    "M1-04": ("recall_summary",),
    "M1-05": ("ndcg",),
    "M1-08": ("refusal_accuracy", "false_refusal_rate"),
}


def compute_via_pipeline(items: Sequence[dict], *, adapter: Any,
                         dataset_version: str,
                         task_id: str = "openkb-eval",
                         adapter_id: str = "",
                         tested_system: str = "",
                         collections: Sequence[dict] | None = None,
                         corpus: dict | None = None,
                         audit: Any = None,
                         trigger_level: str | None = None,
                         formal: bool = False,
                         safety_replay: Any = None,
                         targets: Mapping[str, Any] | None = None,
                         on_progress: Callable[[dict[str, Any]], None] | None = None,
                         result_store: Any = None,
                         metric_ids: Sequence[str] | None = None) -> dict:
    """用组员的执行器算一遍；指标行、编号、结构全部按他的注册表。

    **一行 = 他的一个 code**（他的计算单位），并带 ``requirement_id``
    （他的合同条目）。名称、单位、灯、区间一律取他返回的记录，本层不改写；
    没进执行计划的编码也按他的 ``unavailable`` + ``to_backend_result`` 造一条
    N/A 记录，让 36 行始终齐全、每行的缺席都有原因。

    Args:
        items: 题库条目。
        adapter: 本仓适配器（``probe_layer`` + ``manifest()``）。
        dataset_version: 题库版本指纹，执行器要求非空。
        task_id / adapter_id / tested_system: 执行范围标识。
        collections / corpus / audit: 仅用于 RUN 记录与资产类原因，不参与算分。
        result_store: 可选的报告中心运行档案；传入时按轨道分别保存 RunResult。
        metric_ids: 可选的锁定指标范围（如单一 recall_in_domain）。只运行所列
            指标，其余 36 行在 RUN 台账中仍以 N/A 保留并说明“不在本次范围”；
            这样报告批次只包含锁定范围，批次状态不被他项失败拖成 partial。
            这是复测/新测量“锁定范围”的执行范围，不改变指标口径或阈值。

    Returns:
        ``n / cases / metrics / counts / k_dist / corpus``；``metrics`` 是他的记录形状。
    """
    from .his_inventory import ROWS, decorate, na_record, not_run_reason
    from .pipeline_bridge import (
        CODE_DATASET,
        OurProbeClient,
        _dataset_of,
        build_plan,
        is_private_volume,
        run_plan,
    )

    if formal and trigger_level is None:
        raise ValueError("正式合同清单需要指定 trigger_level")
    if safety_replay is not None and trigger_level != "T0":
        raise ValueError("诊断回放只适用于 T0")
    codes = list(CODE_DATASET)
    if trigger_level is not None:
        # 分级评测：档位准入先看注册表，不在本级的编码连计划都不进
        from .tiering import codes_for_level

        allowed = set(codes_for_level(
            trigger_level,
            formal=formal,
            diagnostic_replay=safety_replay is not None,
        ))
        codes = [c for c in codes if c in allowed]
    if metric_ids is not None:
        requested = [str(item).strip() for item in metric_ids if str(item).strip()]
        if not requested:
            raise ValueError("metric_ids 必须为非空指标名列表")
        unknown = sorted(set(requested) - set(CODE_DATASET))
        if unknown:
            raise ValueError("metric_ids 含未知指标：" + ",".join(unknown))
        requested_set = set(requested)
        codes = [c for c in codes if c in requested_set]
        if not codes:
            raise ValueError("metric_ids 在当前 trigger_level/formal 下没有可执行指标")
    client = OurProbeClient(adapter)

    # 引擎要求**单一轨道**：安全卷只能 PRIVATE、其余只能 PUBLIC。一批题里两类都有
    # （QA-* 与 SEC-*），所以按轨道各签一份计划、各跑一次，再按编码合并结果。
    public_items = [i for i in items if not is_private_volume(_dataset_of(i))]
    private_items = [i for i in items if is_private_volume(_dataset_of(i))]

    plans = []
    for subset, track in ((public_items, "PUBLIC"), (private_items, "PRIVATE")):
        if not subset:
            continue
        candidate = build_plan(subset, codes=codes, dataset_version=dataset_version,
                               task_id=task_id, adapter_id=adapter_id or adapter.name,
                               tested_system=tested_system or "unknown", track=track)
        if candidate.metrics:      # 一种可跑编码都没落地的轨道直接跳过，免得空跑
            plans.append(candidate)
    if not plans:
        raise ValueError("没有可执行的卷与编码组合：检查题库 dataset_id 与 CODE_DATASET")

    total_metrics = sum(len(p.metrics) for p in plans)

    def _relay(plan_: Any, offset: int):
        if on_progress is None:
            return None

        def relay(event: dict[str, Any]) -> None:
            enriched = dict(event)
            enriched["plan_track"] = plan_.scope.track
            enriched["plan_metric_total"] = len(plan_.metrics)
            enriched["global_metric_total"] = total_metrics
            done = int(event.get("completed_metrics") or 0)
            if event.get("stage") == "metric":
                enriched["global_metric_index"] = offset + done + 1
            elif event.get("stage") == "metric_done":
                enriched["global_metric_index"] = offset + done
            on_progress(enriched)

        return relay

    batches = []
    offset = 0
    for plan_ in plans:
        batches.append(run_plan(plan_, client, trigger_level=trigger_level,
                                on_progress=_relay(plan_, offset),
                                safety_replay=safety_replay,
                                targets=targets,
                                result_store=result_store))
        offset += len(plan_.metrics)
    plan = plans[0]

    present = {d.dataset_id for plan_ in plans for d in plan_.datasets}
    produced: dict[str, dict] = {}
    for batch in batches:
        for rec in batch.results:
            produced[str(rec.get("metric_id"))] = decorate(rec)
    # 缺席原因要分清"被测方没这个能力"和"本批没取这份材料"：前者是系统缺陷，
    # 后者是批次边界。capability 声明的 scopes 与本次是否真取了快照，都从这里读。
    manifest = adapter.manifest() if hasattr(adapter, "manifest") else None
    audit_scopes = set(getattr(manifest, "scopes", None) or []) if manifest else None
    audit_supported = manifest.supports("audit") if manifest else None
    # ``audit`` 是探针层的 AuditReport：哪些作用域真的拿到了，要用 available() 问，
    # 不能拿 dict 去推（未授权/未实现的 scope 是 None，不是缺键）。
    audit_present: set[str] = set()
    if audit is not None and hasattr(audit, "available"):
        audit_present = {scope for scope in (audit_scopes or set()) if audit.available(scope)}
    elif isinstance(audit, Mapping):
        audit_present = {str(k) for k, v in audit.items() if v is not None}

    metrics: list[dict] = []
    for row in ROWS:
        record = produced.get(row.code)
        if record is None:
            record = na_record(
                row.code,
                not_run_reason(row.code, dataset_present=present,
                               audit_scopes=audit_scopes, audit_present=audit_present,
                               audit_supported=audit_supported),
                plan.scope)
        metrics.append(record)

    computed = [m for m in metrics
                if m.get("value") is not None and m.get("status") not in {"na", "failed"}]
    return {
        "n": len(items),
        "batch_ids": [batch.batch_id for batch in batches],
        "selection": {
            "trigger_level": trigger_level,
            "formal": bool(formal),
            "diagnostic_replay": safety_replay is not None,
            "codes": sorted(codes),
            "metric_filter": sorted(requested) if metric_ids is not None else None,
        },
        # seen_docs 只留了文档 ID（执行器不需要分数入档），这里还原成最小 chunk 视图，
        # 让 cases.jsonl 的字段与旧 RUN 保持同名同义。
        "cases": [_case_of(item,
                           [{"doc_id": d} for d in
                            client.seen_docs.get(str(item.get("question") or ""), [])],
                           client.seen_answers.get(str(item.get("question") or "")))
                  for item in items],
        "metrics": metrics,
        "counts": {
            "total": len(metrics),
            "computed": len(computed),
            "na": len(metrics) - len(computed),
            "by_status": _count([str(m.get("status") or "") for m in metrics]),
        },
        "k_dist": {},
        "corpus": corpus or {},
    }
