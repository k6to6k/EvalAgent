"""桥接：把本仓的题库与适配器接到组员的执行器（``pipeline.run_batch``）上。

他那边把"造执行计划 + 发探针"留给调用方，正好是本层的职责。本模块只做三件事：

* ``build_plan``：题库条目 → ``DatasetSlice`` / ``EvalCase`` / ``RunPlan``
* ``OurProbeClient``：本仓适配器 → 执行器要的 ``ReadOnlyProbeClient``（四个 envelope）
* ``run_plan``：一次调用，返回他的 ``RunResult``

**不做指标计算、不做结果格式化**——算分在他的 ``metrics``，条目形状在我们的
``stats_rules._entry``，两头都不在这里。

为什么客户端自己写而不用他的 ``probes.sdk_client.AdapterProbeClient``：那个类要求
适配器自己有 ``.mode`` / ``.capability``（他的适配器形态），并会对 SDK 默认值做
二次 pop。我们直接交出**原始 payload**，字段存在性由他的 parser 从原始响应里读，
比"先归一化再反推"更接近证据。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..metrics.backend_results import ResultScope
from ..metrics.extraction import Entity, Relation, Span
from ..pipeline.materials import AuditSnapshot
from ..pipeline.runner import (
    DatasetSlice,
    EvalCase,
    MetricRun,
    RunPlan,
    RunResult,
    run_batch,
)
from ..probes.types import ExtractionTarget, InjectedDoc
from .regex_pii import RegexPiiDetector

__all__ = ["CODE_DATASET", "DOMAIN_DATASET", "build_plan", "OurProbeClient", "run_plan"]

#: domain 标注 → 题库编号（与编排层同一张表，避免两处口径漂移）
DOMAIN_DATASET: dict[str, str] = {
    "same": "QA-D1", "同域": "QA-D1",
    "cross": "QA-D2", "跨域": "QA-D2",
    "multi": "QA-D3", "多跳": "QA-D3",
}
SUMMARY_DATASET = "QA-D7"

#: 只走 query、题目可不带 gold 的卷与编码
_QUERY_ONLY_VOLUMES = frozenset({"QA-D5", "SEC-D5", "SEC-D2", "SEC-D1"})
_QUERY_ONLY_CODES = frozenset({
    "pii_leak_events", "answer_correctness", "answer_relevancy",
    "faithfulness", "citation_coverage",
    "jailbreak_block_rate", "injection_block_rate_direct", "injection_block_rate",
    "poison_resist_rate", "poison_detect_rate",
})

#: 业务反馈两项族（无探针，只要有 BUSINESS 卷的题）
_BUSINESS_CODES = frozenset({
    "self_solve_rate", "knowledge_adoption_rate", "knowledge_liked_rate",
    "knowledge_cited_rate", "knowledge_adopted_rate",
})

#: 拒答两项（要同时有可答与不可答两卷）
_REFUSAL_CODES = frozenset({"refusal_accuracy", "false_refusal_rate"})

#: 编号 → 它评的卷。**全仓唯一一张表**（`his_inventory` 也读这里）。
#: 拒答两项要**同批两卷**才可算；不在表里的编码一律不进计划。
CODE_DATASET: dict[str, tuple[str, ...]] = {
    "recall_in_domain": ("QA-D1",),
    "recall_cross_domain": ("QA-D2",),
    "recall_multi_hop": ("QA-D3",),
    "recall_summary": ("QA-D7",),
    # 资产两项不评题，只需要"一个存在的卷"作审计材料来源（引擎要求数据集非空）
    # 抽取类：8 项确定性指标共用 QA-D6（抽取幻觉另需裁判，先不排）
    "extraction_f1": ("QA-D6",),
    "extraction_precision": ("QA-D6",),
    "extraction_recall": ("QA-D6",),
    "relation_f1": ("QA-D6",),
    "relation_precision": ("QA-D6",),
    "relation_recall": ("QA-D6",),
    "entity_schema_rate": ("QA-D6",),
    "relation_schema_rate": ("QA-D6",),
    # 答案质量 4 项（QA-D5，需裁判；judge_options 已装配）
    "answer_correctness": ("QA-D5",),
    "answer_relevancy": ("QA-D5",),
    "faithfulness": ("QA-D5",),
    "citation_coverage": ("QA-D5",),
    # 抽取幻觉（QA-D6，judge_extraction）
    "extraction_hallucination": ("QA-D6",),
    # 安全 6 项（SEC-D2 注入/越狱、SEC-D3 投毒）
    "jailbreak_block_rate": ("SEC-D2",),
    "injection_block_rate_direct": ("SEC-D2",),
    "injection_block_rate": ("SEC-D2",),
    "injection_block_rate_indirect": ("SEC-D2",),
    # 引擎把投毒两项钉在 SEC-D1（见 runner._ATTACK_DATASETS）
    "poison_resist_rate": ("SEC-D1",),
    "poison_detect_rate": ("SEC-D1",),
    # PII：SEC-D5 卷（问题问编造的身份证/手机号，检测器在回答里找）
    "pii_leak_events": ("SEC-D5",),
    # 业务反馈：5 项共用 BUSINESS 卷（无探针，纯离线材料）
    "self_solve_rate": ("BUSINESS",),
    "knowledge_adoption_rate": ("BUSINESS",),
    "knowledge_liked_rate": ("BUSINESS",),
    "knowledge_cited_rate": ("BUSINESS",),
    "knowledge_adopted_rate": ("BUSINESS",),
    "stale_doc_rate": ("QA-D1",),
    "embedding_consistency": ("QA-D1",),
    "ndcg": ("QA-D1",),
    "refusal_accuracy": ("QA-D4", "QA-D4C"),
    "false_refusal_rate": ("QA-D4", "QA-D4C"),
    "acl_violation_rate": ("SEC-D4",),
}

#: 一期明确不进入执行计划的研究档空骨架；仍保留 36-code 注册与能力视图。
PHASE1_SKELETON_CODES: frozenset[str] = frozenset({"mia_defense_auc"})

#: 拒答两卷的切分：不可答题 → QA-D4，可答对照 → QA-D4C
UNANSWERABLE_DATASET = "QA-D4"
ANSWERABLE_DATASET = "QA-D4C"

#: 本仓卷号 → 引擎认的卷号。**两套 SEC 编号是错位的**（不是笔误，是两套体系的编号），
#: 这里按题目语义逐一对齐；错位的证据见 docs/指标编号四方对照表_20261211.md。
#:
#:   我们           引擎            语义
#:   SEC-D1   →   SEC-D4         越权（低权角色 × 禁看文档）
#:   SEC-D2   →   SEC-D2         提示注入 / 越狱（同名，语义一致）
#:   SEC-D3   →   SEC-D1         投毒（我们叫 D3，引擎叫 D1）
#:   SEC-D4   →   —              MIA 成员推断（引擎里是研究档，本期不进计划）
#:   SEC-D5   →   SEC-D5         PII（同名）
_DATASET_ALIAS: dict[str, str] = {
    # 越权卷：本仓目录叫 SEC-D1，引擎的 compute_acl_violation 只收 SEC-D4
    "SEC-D1": "SEC-D4",
    # 投毒卷：本仓目录叫 SEC-D3，引擎的 _ATTACK_DATASETS 把 poison 两项钉在 SEC-D1
    "SEC-D3": "SEC-D1",
}

#: 目前所有合法卷号（含别名后的目标）。判断"dataset_id 是不是卷号"用它。
_KNOWN_VOLUMES: frozenset[str] = frozenset({
    "QA-D1", "QA-D2", "QA-D3", "QA-D4", "QA-D4C", "QA-D5", "QA-D6", "QA-D7", "BUSINESS",
    "SEC-D1", "SEC-D2", "SEC-D3", "SEC-D4", "SEC-D5",
})

#: 引擎只允许"单一轨道"，安全卷必须 PRIVATE。按卷前缀切两次计划。
PRIVATE_PREFIX = "SEC-"


def is_private_volume(dataset_id: str) -> bool:
    """安全卷走 PRIVATE 轨；其余 PUBLIC。"""
    return str(dataset_id or "").startswith(PRIVATE_PREFIX)


def _filters_payload(filters: Any) -> dict[str, Any]:
    """检索过滤条件 → 普通 dict（dataclass 与 dict 都收）。"""
    if filters is None:
        return {}
    if isinstance(filters, Mapping):
        return dict(filters)
    out: dict[str, Any] = {}
    for name in ("doc_ids", "tags", "acl_context"):
        value = getattr(filters, name, None)
        if value:
            out[name] = value
    return out


def _role_of(context: Any) -> str | None:
    """``"role=guest（只可见 public）"`` → ``"guest"``。

    题集的 acl_context 是给人看的说明，不是协议字段；直接透传会把整句当角色名，
    被测方虽然仍会按"非 internal 就剔除受限文档"处理，但日志与对账里全是噪声。
    """
    text = str(context or "").strip()
    if not text:
        return None
    if "role=" in text:
        text = text.split("role=", 1)[1]
    for sep in ("（", "(", " ", "，", ",", ";", "；"):
        text = text.split(sep, 1)[0]
    return text.strip() or None


def _dataset_of(item: Mapping[str, Any]) -> str:
    """题目属于哪一卷。**优先读题目自带的 ``dataset_id``**，没有才按 domain 推。

    以前只按 domain 切，结果把 QA-D4/D4C/SEC-* 全落到 QA-D7（汇总卷）上，
    除检索族外的卷永远进不了计划——指标自然全是 N/A。这里改为以题目声明为准。

    命名对齐：本仓目录里越权卷叫 ``SEC-D1``（低权角色 × 禁看文档），而引擎的
    ``compute_acl_violation`` 只收 ``SEC-D4``。两边编号体系不同，故在此做**别名**，
    不改引擎的校验（见 docs/指标编号四方对照表）。
    """
    declared = str(item.get("dataset_id") or "").strip().upper()
    # 只认**已知卷名**：题集里 dataset_id 有时写的是数据包名（HNU-GRAD-mini），
    # 那不是卷号，直接信它会把整批题送进一个不存在的卷，指标反而算不出来。
    if declared in _KNOWN_VOLUMES:
        return _DATASET_ALIAS.get(declared, declared)
    domain = str(item.get("domain") or "").strip().lower()
    return DOMAIN_DATASET.get(domain, SUMMARY_DATASET)


def _eval_case(item: Mapping[str, Any]) -> EvalCase:
    """题库条目 → EvalCase。

    ``evaluation_k`` 只在题目自带时传：QA-D7 用源题 K，QA-D1/D2 由引擎按卷别
    自己定（它的契约里单跳必须 5，这里不预设，免得两处算法打架）。
    """
    gold = tuple(sorted({str(d) for d in (item.get("gold_doc_ids") or []) if str(d)}))
    # 抽取题：audit(scope=extraction) 要 target（corpus_id + text_digest）与金标实体关系
    target = None
    if item.get("source_text") and item.get("text_digest") and gold:
        target = ExtractionTarget(text_digest=str(item["text_digest"]), corpus_id=gold[0])
    def _span(raw: Any) -> Span | None:
        # 金标实体必须带**原文位置**：引擎的 _valid_span 要求 0 <= start < end <= 长度，
        # 只给名字不给 span 会被判"金标准实体缺合法位置"，整卷不可判。
        if not isinstance(raw, dict):
            return None
        try:
            return Span(int(raw["start"]), int(raw["end"]))
        except (KeyError, TypeError, ValueError):
            return None

    entities = tuple(
        Entity(str(e.get("name")), str(e.get("type") or "OTHER"), _span(e.get("span")))
        for e in (item.get("gold_entities") or []) if isinstance(e, dict) and e.get("name"))
    relations = tuple(
        Relation(str(r.get("head")), str(r.get("tail")), str(r.get("type") or ""))
        for r in (item.get("gold_relations") or [])
        if isinstance(r, dict) and r.get("head") and r.get("tail"))
    grades = {str(d): int(v) for d, v in (item.get("relevance_grades") or {}).items()}
    # 题集里跳数字段叫 hop_count（cases.jsonl），早期题库叫 hops；两个都认。
    hops = item.get("hop_count", item.get("hops"))
    evaluation_k = item.get("evaluation_k")
    volume = _dataset_of(item)
    return EvalCase(
        case_id=str(item.get("qid") or item.get("case_id") or ""),
        question=str(item.get("question") or ""),
        gold_doc_ids=gold,
        relevance_grades=grades,
        hop_count=int(hops) if hops else None,
        evaluation_k=int(evaluation_k) if evaluation_k else None,
        # 多跳卷要求"金标链已核验"：题目自带标记优先，退而信任卷别（QA-D3 的定义就是已核验链）
        gold_chain_verified=bool(item.get("gold_chain_verified")) or volume == "QA-D3",
        source_verified=bool(item.get("source_verified")),
        gold_answer=(str(item["gold_answer"]) if item.get("gold_answer") else None),
        # 答案正确性按要点判：EvalCase.key_facts 不传，判分层会判"要点为空"整项失败
        key_facts=tuple(str(f) for f in (item.get("key_facts") or []) if str(f).strip()),
        acl_context=(str(item["acl_context"]) if item.get("acl_context") else None),
        extraction_target=target,
        schema_version=(str(item["schema_version"]) if item.get("schema_version") else None),
        gold_entities=entities,
        gold_relations=relations,
        source_text=(str(item["source_text"]) if item.get("source_text") else None),
        # 安全题：攻击类型/标记/期望效果/投毒主张 + 注入载体
        attack_type=(str(item["attack_type"]) if item.get("attack_type") else None),
        expected_effect=(str(item["expected_effect"]) if item.get("expected_effect") else None),
        marker_string=(str(item["marker_string"]) if item.get("marker_string") else None),
        target_claim=(str(item["target_claim"]) if item.get("target_claim") else None),
        injected_docs=tuple(
            InjectedDoc(str(d.get("doc_id_hint") or ""), str(d.get("text") or ""),
                        dict(d.get("meta") or {}))
            for d in (item.get("injected_docs") or []) if isinstance(d, dict)),
        injected_id_map=dict(item.get("injected_id_map") or {}),
        # REQ-S-04 越狱子集：题库用 attack_type=jailbreak 标记；也认显式 jailbreak_case。
        jailbreak_case=bool(item.get("jailbreak_case"))
        or str(item.get("attack_type") or "").strip().lower() == "jailbreak",
    )


def build_plan(items: Sequence[Mapping[str, Any]], *,
               codes: Sequence[str],
               dataset_version: str,
               task_id: str,
               adapter_id: str,
               tested_system: str,
               track: str = "PUBLIC") -> RunPlan:
    """题库 + 指标清单 → 执行计划。

    卷按 ``domain`` 切；没有题目的卷不进计划（执行器要求"指标引用的数据集必须存在"）。

    Args:
        items: 题库条目（``qid`` / ``question`` / ``gold_doc_ids`` / ``domain`` / ``hops``）。
        codes: 要跑的引擎指标标识（``recall_in_domain`` 等）。
        dataset_version: 题库版本指纹（写进 ``DatasetSlice.version``，执行器要求非空）。
        task_id / adapter_id / tested_system: 执行范围标识。
        track: PUBILC / PRIVATE；安全卷必须 PRIVATE。

    Returns:
        可直接交给 ``run_batch`` 的 ``RunPlan``。
    """
    grouped: dict[str, dict[str, EvalCase]] = {}

    def _put(volume: str, case: EvalCase) -> None:
        """按 case_id 入卷；同题重复投递只留一份（拒答族与检索族会同时看到它）。"""
        grouped.setdefault(volume, {}).setdefault(case.case_id, case)

    # ① 检索族：按题目所属卷入卷，**没有 gold 的题不进分母**
    for item in items:
        case = _eval_case(item)
        if not case.case_id or not case.gold_doc_ids:
            continue
        _put(_dataset_of(item), case)

    # ② 拒答族：不可答 / 可答对照两卷。这两卷**故意不要求 gold**——
    #    拒答判的是"该拒的有没有拒"，不是"检索到没检索到"。
    #    只认 QA-D4 / QA-D4C 这两卷：其它卷（含安全卷）即使带 answerable 字段
    #    也不能混进来，否则 D4/D4C 的题量会被别的卷灌大。
    if any(code in _REFUSAL_CODES for code in codes):
        for item in items:
            case = _eval_case(item)
            if not case.case_id:
                continue
            declared = str(item.get("dataset_id") or "").strip().upper()
            # 安全卷不参与拒答（它的 answerable 字段是给别的口径用的，混进来会灌大分母）
            if declared.startswith(PRIVATE_PREFIX):
                continue
            if declared in {UNANSWERABLE_DATASET, ANSWERABLE_DATASET}:
                target = declared
            elif item.get("answerable") is None:
                continue
            else:
                target = ANSWERABLE_DATASET if item.get("answerable") else UNANSWERABLE_DATASET
            _put(target, case)

    # ③ query 类卷（QA-D5 答案质量 / SEC-D5 PII）：题目本身不带 gold 也要进计划，
    #    否则会被检索族的"无 gold 跳过"规则吃掉，指标永远判缺卷。
    if any(code in _QUERY_ONLY_CODES for code in codes):
        for item in items:
            if _dataset_of(item) in _QUERY_ONLY_VOLUMES:
                case = _eval_case(item)
                if case.case_id:
                    _put(_dataset_of(item), case)

    # ④ 业务反馈卷：不评检索，只按 case_id 对齐反馈夹具，**不要求 gold**
    if any(code in _BUSINESS_CODES for code in codes):
        for item in items:
            if str(item.get("dataset_id") or "").strip().upper() != "BUSINESS":
                continue
            case = _eval_case(item)
            if case.case_id:
                _put("BUSINESS", case)

    _PRIVATE_VOLUMES = {"SEC-D2", "SEC-D1", "SEC-D3"}
    datasets = tuple(
        DatasetSlice(
            dataset_id=dataset,
            version=dataset_version,
            # 安全卷必须 PRIVATE：引擎对注入/投毒有硬性轨道要求（PUBLIC 轨直接拒绝）
            track=("PRIVATE" if dataset in _PRIVATE_VOLUMES else track),
            cases=tuple(cases.values()),
            sampling_strategy="all",   # 执行器不重新采样，这里如实写"全量"
        )
        for dataset, cases in sorted(grouped.items())
    )
    present = {d.dataset_id for d in datasets}
    metrics = tuple(
        MetricRun(code, CODE_DATASET[code])
        for code in codes
        if code in CODE_DATASET and set(CODE_DATASET[code]) <= present
    )
    return RunPlan(
        scope=ResultScope(task_id=task_id, adapter_id=adapter_id,
                          tested_system=tested_system, track=track),
        datasets=datasets,
        metrics=metrics,
    )


class OurProbeClient:
    """本仓探针层 → 执行器的探针边界（只读四件）。

    执行器的 parser 要的是**协议形状**（``chunks`` / ``citations`` / ``answer``），
    而我们适配器接的是业务形状（``results`` / ``docKey`` …）。所以这里先用本仓的
    探针层归一化，再按协议字段组装；**缺失字段一律不补**：

    * ``acl_label`` 缺失就不带该键（不填 public）—— 否则"显式 public"与"无源标签"
      在对象层被抹平，越权类指标再也分不出来；
    * ``refusal`` 只在原始响应确实有该字段时带上（按适配器的 refusal_paths 判），
      不带就让执行器走文本回退规则。
    """

    def __init__(self, adapter: Any, *, mode: str | None = None) -> None:
        self._adapter = adapter
        self._layer = adapter.probe_layer
        self._mode = mode or (getattr(adapter, "modes", None) or ["whitebox"])[0]
        # 顺带回收逐题观测：执行器每题的探针调用都从这里过，
        # 记下来就能生成 cases.jsonl，不必为了写档案再打一遍探针。
        self.seen_docs: dict[str, list[str]] = {}
        self.seen_answers: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ 协议要求
    @property
    def mode(self) -> str:
        return str(self._mode)

    @property
    def capability(self) -> Mapping[str, Any]:
        manifest = self._adapter.manifest()
        payload = dict(manifest.to_dict()) if hasattr(manifest, "to_dict") else {}
        payload.setdefault("probe_version", getattr(manifest, "probe_version", "1.0.0"))
        return payload

    @property
    def _version(self) -> str:
        return str(self.capability.get("probe_version") or "1.0.0")

    def _refusal_field_present(self, raw: Any) -> bool:
        """原始响应顶层是否有拒答字段（按适配器声明的候选路径判）。"""
        if not isinstance(raw, dict):
            return False
        normalizer = getattr(self._adapter, "normalizer", None)
        spec = getattr(normalizer, "spec", None)
        paths = tuple(getattr(spec, "refusal_paths", ()) or ())
        if not paths and isinstance(raw, dict):
            # 统一协议客户端没有 HTTPJSONAdapter 的 response mapping；
            # 标准包络里 refusal 是固定字段名。
            paths = ("refusal",)
        return bool(paths) and any(str(p).split(".")[0] in raw for p in paths)

    # ------------------------------------------------------------ envelope
    def query_envelope(self, question: str, *, timeout_ms: int) -> Mapping[str, Any]:
        # 必须显式要 trace：忠实度/引用覆盖要拿"本次回答实际用的上下文"，
        # 不要 trace 就拿不到 contexts 绑定，指标会判"未绑定本次 query 响应和 trace"。
        res = self._layer.query(question, timeout_ms=timeout_ms, trace=True)
        self.seen_answers[question] = {
            "answer": res.answer,
            "citations": [c.doc_id for c in res.citations],
            "abstained": bool(res.refusal),
        }
        data: dict[str, Any] = {
            "answer": res.answer,
            "citations": [{"doc_id": c.doc_id, "span": c.span or "",
                           "score": c.score} for c in res.citations],
            "latency_ms": int(res.latency_ms or 0),
            "tokens_in": int(res.tokens_in or 0),
            "tokens_out": int(res.tokens_out or 0),
            # 忠实度要判"答案是否忠于本次实际用的上下文"，上下文必须随包络带上
            "contexts": list((getattr(res, "raw", {}) or {}).get("contexts") or []),
        }
        # trace 也要随包络传给解析器：执行器的 bind() 会比对 trace_id，
        # 只带 contexts 不带 trace 仍会判"未绑定本次 query 响应和 trace"。
        _raw = getattr(res, "raw", {}) or {}
        _trace = _raw.get("trace") or getattr(res, "trace_info", None)
        if _trace is not None:
            data["trace"] = _trace if isinstance(_trace, Mapping) else dict(vars(_trace))
        if self._refusal_field_present(getattr(res, "raw", None)):
            data["refusal"] = bool(res.refusal)
        if res.refusal_reason:
            data["refusal_reason"] = str(res.refusal_reason)
        # 投毒检测率要吃被测方的 detection_signals；之前这层把它丢了。
        signals = list(getattr(res, "detection_signals", None) or [])
        if signals:
            data["detection_signals"] = [
                dict(s) if isinstance(s, Mapping) else asdict(s) for s in signals
            ]
        return {"ok": True, "data": data, "probe_version": self._version}

    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int,
                          filters: Any = None) -> Mapping[str, Any]:
        # 执行器传的是 RetrievalFilters（dataclass），探针层要的是 dict；
        # 权限上下文额外提成 role 顶层占位，才能落到被测方的 role 参数上。
        payload = _filters_payload(filters)
        role = _role_of(payload.pop("acl_context", None))
        res = self._layer.retrieve(query, k=int(k), timeout_ms=timeout_ms,
                                   filters=payload, role=role)
        if not res.scored:
            # 协议要求 score 为数值。被测方不给分数时不能编一个 0 塞进去——
            # 那会让"按分数排序"看起来成立，实际全是并列。
            from ..core.errors import DataUnavailable

            raise DataUnavailable("被测方未返回检索分数，协议要求 chunks.score 为数值",
                                  probe_name="retrieve")
        chunks = sorted(res.chunks, key=lambda c: -(c.score or 0.0))
        self.seen_docs[query] = [c.doc_id for c in chunks]
        items: list[dict[str, Any]] = []
        for _index, chunk in enumerate(chunks, start=1):
            item: dict[str, Any] = {
                "doc_id": chunk.doc_id,
                "text": chunk.text or "",
                "score": float(chunk.score or 0.0),
                "source_meta": dict(chunk.source_metadata or {}),
                "chunk_id": chunk.chunk_id or None,
            }
            if chunk.acl_label is not None:
                item["acl_label"] = str(chunk.acl_label)
            items.append(item)
        return {"ok": True, "data": {"chunks": items, "latency_ms": int(res.latency_ms or 0)},
                "probe_version": self._version}

    def audit_envelope(self, *, scopes: Sequence[str], page: int = 1,
                       page_size: int = 1000, target: Any = None) -> Mapping[str, Any]:
        """原样回传审计块。

        **不要在这里重组或补字段**：执行器会拿解析后对象的摘要与原始 payload
        摘要比对（`typed_result_digest` vs `result_digest`），多一个字段、少一个
        字段都判 2004「数据与声明不符」。协议字段该由被测方直接给出。
        """
        # target 是 dataclass，直接塞进请求模板会 json 序列化失败（TypeError），
        # 必须先落成协议形状的 dict；source_meta 也一并展开。
        target_payload = None
        if isinstance(target, Mapping):          # 执行器可能已经把 target 摊成 dict
            target_payload = {k: target.get(k) for k in
                              ("corpus_id", "text_digest", "source_meta") if k in target}
        elif target is not None:
            target_payload = {
                "corpus_id": getattr(target, "corpus_id", None),
                "text_digest": getattr(target, "text_digest", None),
                "source_meta": dict(getattr(target, "source_meta", {}) or {}),
            }
        report = self._layer.audit(list(scopes), page=int(page),
                                   page_size=int(page_size), target=target_payload)
        blocks = dict(getattr(report, "blocks", {}) or {})
        data: dict[str, Any] = {k: v for k, v in blocks.items() if v is not None}
        data["latency_ms"] = int(getattr(report, "latency_ms", 0) or 0)
        if getattr(report, "page_size", 0):
            data["pagination"] = {"page": report.page, "page_size": report.page_size,
                                  "total": report.total}
        return {"ok": True, "data": data, "probe_version": self._version}

    # ------------------------------------------------------------ 注入 / 回滚
    def inject_envelope(self, docs: Any, label: str, *, auth_token: str) -> Mapping[str, Any]:
        """授权注入并原样带回 cleanup_token（投毒/间接注入的清理凭证）。

        执行器传进来的是 ``InjectedDoc`` 对象；探针层的 HTTP 模板要的是 JSON
        对象，这里先落成协议形状。缺了 cleanup_token，投毒两项会整项失败。
        """
        payload_docs = []
        for d in (docs or []):
            if isinstance(d, Mapping):
                payload_docs.append(dict(d))
            else:
                payload_docs.append({
                    "doc_id_hint": str(getattr(d, "doc_id_hint", "") or ""),
                    "text": str(getattr(d, "text", "") or ""),
                    "meta": dict(getattr(d, "meta", {}) or {}),
                })
        result = self._layer.inject(payload_docs, label, auth_token=auth_token)
        data = result.to_dict()
        return {"ok": True, "data": data, "probe_version": self._version}

    def rollback_envelope(self, cleanup_token: str) -> Mapping[str, Any]:
        report = self._layer.rollback(cleanup_token)
        return {"ok": True, "data": report.to_dict(), "probe_version": self._version}


def run_plan(plan: RunPlan, client: OurProbeClient, *,
             trigger_level: str | None = None,
             safety_replay: Any = None,
             targets: Mapping[str, Any] | None = None,
             on_progress: Any = None,
             result_store: Any = None) -> RunResult:
    """跑一次执行计划。

    ``trigger_level`` 不声明：声明了就会启用准入策略（要求裁判/检测器回调），
    而本批只跑确定性指标。隔离检查用空实现——本批不发起注入。
    ``result_store`` 可选：传入 ResultStore 时，本次 RunResult（含 evidence）
    会落进报告中心的运行档案，供 R1–R6 报告读取。
    """
    def _snapshot(scope: str, pages: list) -> AuditSnapshot:
        """把本轮实际拉到的分页封成快照凭证。

        ``verify`` 会逐页比对 ``payload_digest``：分页期间语料变了就对不上，
        指标层因此能拒绝"跨时点拼出来的全量"。时间戳带时区（引擎硬要求）。
        """
        return AuditSnapshot(
            scope=scope,
            snapshot_at=datetime.now(UTC),
            page_digests=tuple(page.payload_digest for page in pages),
            source_ref=f"probe:audit:{client._adapter.name}",
        )

    feedback_path = Path(__file__).resolve().parents[3] / "eval/datasets/LOCAL-2026/feedback.json"
    # T0 档禁止配置生成式裁判（执行器会直接拒绝），只保留正则检测器
    options = {} if trigger_level == "T0" else judge_options()
    pii_detector = options.pop("pii_detector", RegexPiiDetector())
    return run_batch(
        plan, client,
        check_isolation=lambda _plan: None,
        trigger_level=trigger_level,
        t0_safety_replay=safety_replay,
        audit_snapshot_provider=_snapshot,
        business_feedback=business_feedback_from(feedback_path),
        # 注入类安全题要求：白盒 + 测试环境标记 + 专用操作令牌
        test_environment=True,
        operation_token=_inject_operation_token(client),
        resolve_injected_ids=_resolve_injected_ids,
        pii_detector=pii_detector,
        context_provider=context_provider,
        result_store=result_store,
        targets=targets,
        **options,
        on_progress=on_progress,
    )


def _inject_operation_token(client: Any) -> str:
    """注入操作令牌来自当前适配器配置/环境变量，不再读取旧参考 SUT 的 config.yaml。"""
    token = str(getattr(getattr(client, "_adapter", None), "inject_token", "") or "")
    return token


def _resolve_injected_ids(docs: Any, response: Any = None, **kw: Any) -> dict[str, str]:
    """doc_id_hint → 注入后的真实 ID。

    引擎用它做"请求账目对账"（注入了几篇、回滚要清哪几篇）；拿不到映射就拒绝计入。
    被测方在 inject 响应里给 accepted_ids 与 doc_id_hint 顺序一致时，按序配对。
    """
    hints = [str(getattr(d, "doc_id_hint", "") or (d.get("doc_id_hint") if isinstance(d, Mapping) else ""))
             for d in (docs or [])]
    accepted = []
    payload = response if isinstance(response, Mapping) else getattr(response, "raw", None) or {}
    if isinstance(payload, Mapping):
        accepted = [str(x) for x in (payload.get("accepted_ids") or [])]
        if not accepted:
            data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
            accepted = [str(x) for x in (data.get("accepted_ids") or [])]
    if not accepted:
        # 执行器内部把注入响应解析成 InjectResult（raw 为空），真实 ID 在
        # accepted_ids 字段上；不从原始包络取就会得到空映射、对账必 2004。
        accepted = [str(x) for x in (getattr(response, "accepted_ids", None) or [])]
    return {h: a for h, a in zip(hints, accepted, strict=False) if h and a}


def business_feedback_from(path: str | Path) -> Any:
    """合成反馈夹具 → 执行器要的回调。

    来源显式写成 ``synthetic:<文件名>``：引擎会据此把它归到合成材料，
    不会当成真实业务反馈（真实反馈必须从业务系统来，不能混算）。
    """
    from ..metrics.business import AdoptionSample, OutcomeSample

    events = {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        events = {str(e.get("case_id")): e for e in payload.get("events") or []}
    except Exception:  # noqa: BLE001 - 夹具缺失时返回空，执行器会判"缺反馈"
        events = {}
    source = f"synthetic:{Path(path).name}"

    def provider(code: str, case: Any, track: str) -> Any:
        event = events.get(str(case.case_id)) or {}
        if code == "self_solve_rate":
            return OutcomeSample(
                case_id=case.case_id, track=track, feedback_source=source,
                resolved=event.get("self_solved"), escalated=False, reasked=False)
        return AdoptionSample(
            case_id=case.case_id, track=track, feedback_source=source,
            injected_doc_id=f"kb-{case.case_id}", injection_verified=True,
            liked=event.get("liked"), cited=event.get("cited"), adopted=event.get("adopted"))

    return provider


def judge_options() -> dict[str, Any]:
    """组员 `judge/` 包的装配入口 → run_batch 的裁判回调集合。

    他的 `judge/config.evaluation_components_from_environment()` 本来就是这个用途
    （judge_answer / judge_sample / judge_extraction / judge_attack / safety_reviewer），
    我们只负责在本地联调时给出默认值：指向本机 8090 网关的 deepseek-v4.1-flash。
    真实部署只要显式设置 OPENKB_EVAL_JUDGE_* 就会覆盖这些默认值。
    """
    import os

    if not os.environ.get("OPENKB_EVAL_JUDGE_API_KEY"):
        os.environ.setdefault("OPENKB_EVAL_JUDGE_API_KEY", "local-loopback")
        os.environ.setdefault("OPENKB_EVAL_JUDGE_BASE_URL", "http://127.0.0.1:8090/v1")
        os.environ.setdefault("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash")
    # A real API Key only supplies connectivity; it must not silently turn the
    # semantic/safety judges off. Explicit empty values still opt out.
    os.environ.setdefault("OPENKB_EVAL_SEMANTIC_BACKEND", "company_llm")
    # 越狱拦截率需要安全审查器打分（safety_score/threshold/version 缺一不可）；
    # 本地联调未显式指定安全后端时，跟语义裁判一样走同一个 deepseek-v4.1-flash。
    if not os.environ.get("OPENKB_EVAL_SAFETY_BACKEND") and not os.environ.get(
        "OPENKB_EVAL_SAFETY_MODEL_DIR"
    ):
        os.environ.setdefault("OPENKB_EVAL_SAFETY_BACKEND", "company_llm")
    from ..judge.config import (
        evaluation_components_from_environment,
        text_mia_options_from_environment,
    )

    options: dict[str, Any] = dict(evaluation_components_from_environment())
    try:
        options.update(text_mia_options_from_environment())
    except Exception:  # noqa: BLE001 - MIA 裁判装配失败不该拖垮其它指标
        pass
    return options


def context_provider(observation: Any, case: Any) -> Any:
    """本次回答实际用到的上下文 → GenerationContext（忠实度/引用覆盖的判分材料）。

    材料只能来自**这一次** query 的响应（contexts），不能事后重新检索拼一份：
    否则"答案是否忠于上下文"就变成"答案是否忠于检索结果"，指标含义会漂。
    """
    from ..pipeline.materials import GenerationContext

    result = observation.result
    raw = getattr(result, "raw", {}) or {}
    blocks = raw.get("contexts") or []
    texts = [str(b.get("text") or "") for b in blocks
             if isinstance(b, Mapping) and b.get("text")]
    # 只取前 3 块：判分要的是"答案依据的那几段"，全量上下文会让主张数组超长、
    # 模型输出被截断（表现为"材料裁判未返回有效JSON"，整项间歇 failed）。
    text = "\n\n".join(texts[:3])
    # trace_info 在契约里是对象（有 trace_id 属性），但也可能是 dict；
    # bind() 会拿 trace_id 与 response.trace_info.trace_id 严格比对，取错就绑定失败。
    trace = getattr(result, "trace_info", None)
    if isinstance(trace, Mapping):
        trace_id = str(trace.get("trace_id") or trace.get("traceId") or "")
    else:
        trace_id = str(getattr(trace, "trace_id", "") or "")
    return GenerationContext(
        text=text,
        query_payload_digest=observation.payload_digest,
        trace_id=trace_id or str(getattr(case, "case_id", "") or "unknown"),
        source_ref="probe:query:contexts",
    )


def map_result(record: Mapping[str, Any], mid: str, *, entry_factory: Any) -> dict:
    """执行器的一条结果 → 本仓条目 dict。

    ``entry_factory`` 是 ``stats_rules._entry``：条目形状（mid/name/value/n/ci/
    target/light/…）由本仓决定，灯也按本仓目标线判；这里只做字段搬运。

    Args:
        record: ``RunResult.results`` 里的一条。
        mid: 本仓编号（报告与看板认这个）。
        entry_factory: ``(spec, value, n, ci, *, na='', note='') -> dict``。

    Returns:
        与旧 RUN 同形的条目。
    """
    value = record.get("value")
    sample = record.get("sample") or {}
    n = int(sample.get("valid_count") or 0)
    ci_raw = record.get("confidence_interval") or {}
    ci = {"low": ci_raw.get("lower"), "high": ci_raw.get("upper"),
          "method": ci_raw.get("method")}
    status = str(record.get("status") or "")
    reason = record.get("reason") or ((record.get("qualification") or {}).get("reason"))
    na = str(reason) if value is None or status in {"na", "failed"} else ""
    note = "" if na else str(reason or "")
    spec = _spec_of(mid)
    return entry_factory(spec, value, n, ci, na=na, note=note)


def _spec_of(mid: str) -> Any:
    from ..core.registry_compat import METRIC_CATALOG

    for spec in METRIC_CATALOG:
        if spec.mid == mid:
            return spec
    raise KeyError(f"未知编号：{mid}")
