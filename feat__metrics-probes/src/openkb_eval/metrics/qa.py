"""问答指标：faithfulness、拒答准确率与误拒率、答案正确性。"""

from __future__ import annotations

import unicodedata
from typing import Any

from openkb_eval.metrics.answer_inputs import AnswerSample, answer_material
from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.common import (
    aggregate,
    aggregate_ratio,
    check_batch,
    unavailable,
    use_judgement,
)

REFUSAL_RULE_VERSION = "j04-whitelist-v1"
# 完整话术匹配，避免把“不是无法回答”或部分回答中的短语当作拒答。
REFUSAL_WHITELIST = frozenset(
    {
        "无法回答",
        "没有相关信息",
        "超出知识范围",
        "抱歉，无法回答",
        "抱歉，没有相关信息",
        "该问题超出知识范围",
    }
)


def _refusal_signal(s: AnswerSample) -> tuple[bool | None, str]:
    if s.refusal_present:
        return (
            (s.response.refusal, "explicit_field")
            if type(s.response.refusal) is bool
            else (None, "invalid_refusal_field")
        )
    text = unicodedata.normalize("NFKC", s.response.answer).strip()
    text = text.rstrip("。.!！?？")
    if text in REFUSAL_WHITELIST:
        return True, "whitelist"
    if all(char.isspace() or unicodedata.category(char).startswith("P") for char in text):
        return True, "empty_or_punctuation"
    # J-04 的“不判拒答”：非空内容、近似/部分回答及转介按非拒答处理。
    return False, "non_refusal_content"


def compute_refusal(samples: list[AnswerSample]) -> dict[str, MetricResult]:
    """甲方回复 04：J-04 字段、版本化白名单、空答/标点三级判定。

    Args: samples
    Returns: dict[str, MetricResult]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_refusal(samples)
    """
    check_batch(samples, {"QA-D4", "QA-D4C"})
    codes = {"QA-D4": "refusal_accuracy", "QA-D4C": "false_refusal_rate"}
    if {s.dataset_id for s in samples} != set(codes):
        return {
            code: unavailable(code, "不可答集与可答对照集必须同批提供") for code in codes.values()
        }
    results = {}
    for dataset, code in codes.items():
        rows = []
        for sample in samples:
            if sample.dataset_id != dataset:
                continue
            refused, source = _refusal_signal(sample)
            row: dict[str, Any] = {
                "case_id": sample.case_id,
                "value": None if refused is None else float(refused),
                "decision_source": source,
            }
            if refused is None:
                row["na_reason"] = "原始 refusal 字段类型无效"
            rows.append(row)
        result = aggregate(code, rows, binary=True)
        assert result.detail is not None
        result.detail.update(
            refusal_rule_version=REFUSAL_RULE_VERSION,
            refusal_whitelist=sorted(REFUSAL_WHITELIST),
            fallback_count=sum(r["decision_source"] != "explicit_field" for r in rows),
        )
        results[code] = result
    return results


def compute_answer_correctness(
    samples: list[AnswerSample],
    *,
    contradiction_penalty: float = 0.5,
) -> MetricResult:
    """REQ-S-03：消费逐要点判定，覆盖/矛盾互斥，不自行猜测语义。

    Args: samples, contradiction_penalty
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_answer_correctness(samples, contradiction_penalty=contradiction_penalty)
    """
    check_batch(samples, {"QA-D5"})
    if not 0 <= contradiction_penalty <= 1:
        raise ValueError("矛盾扣分系数必须在 0..1")
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if not s.gold_answer or not s.key_facts or len(set(s.key_facts)) != len(s.key_facts):
                raise ValueError("缺标准答案、要点为空或重复")
            if set(s.fact_judgements) != set(s.key_facts):
                raise ValueError("逐要点判定必须完整对应 key_facts")
            labels = [
                use_judgement(
                    s.fact_judgements[f],
                    answer_material(s),
                    {"covered", "contradicted", "untouched"},
                    row,
                )
                for f in s.key_facts
            ]
            covered, contradicted = labels.count("covered"), labels.count("contradicted")
            row.update(
                value=max(0, covered - contradiction_penalty * contradicted) / len(labels),
                covered=covered,
                contradicted=contradicted,
                key_fact_count=len(labels),
            )
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    result = aggregate("answer_correctness", rows, point_only_below=30)
    assert result.detail is not None
    result.detail["contradiction_penalty"] = contradiction_penalty
    return result


def compute_answer_relevancy(samples: list[AnswerSample]) -> MetricResult:
    """汇总逐题切题判定，空答和纯拒答按零分计。

    Args: samples
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_answer_relevancy(samples)
    """
    check_batch(samples, {"QA-D5"})
    rows: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if not s.response.answer.strip() or s.pure_refusal is True:
                row.update(value=0.0, decision_source="empty_or_pure_refusal")
            else:
                if s.pure_refusal is None:
                    raise ValueError("尚未完成纯拒答前置检查")
                label = use_judgement(
                    s.relevancy_judgement, answer_material(s), {"relevant", "irrelevant"}, row
                )
                row["value"] = float(label == "relevant")
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    return aggregate("answer_relevancy", rows, binary=True, point_only_below=30)


def compute_faithfulness(samples: list[AnswerSample]) -> dict[str, MetricResult]:
    """REQ-S-02：按全部可判定主张计数，按题整组 bootstrap；引用覆盖率另列。

    Args: samples
    Returns: dict[str, MetricResult]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_faithfulness(samples)
    """
    check_batch(samples, {"QA-D5"})
    rows: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    for s in samples:
        row: dict[str, Any] = {"case_id": s.case_id, "value": None}
        cr: dict[str, Any] = {"case_id": s.case_id, "value": None}
        try:
            if not s.context_verified or s.context_snapshot is None:
                raise ValueError("缺本次生成实际上下文快照")
            if not s.claims or len({c.claim_id for c in s.claims}) != len(s.claims):
                raise ValueError("主张为空或标识重复")
            digest = answer_material(s)
            use_judgement(
                s.decomposition_judgement, digest, {"complete"}, row, scope="decomposition"
            )
            labels: list[str] = []
            cited = 0
            for c in s.claims:
                label = use_judgement(
                    c.judgement,
                    digest,
                    {"supported", "unsupported", "contradictory", "unjudgeable"},
                    row,
                    scope="claim",
                )
                if label == "unjudgeable":
                    continue
                span = c.evidence_span
                located = span is not None and 0 <= span[0] < span[1] <= len(s.context_snapshot)
                if label == "supported" and not located:
                    raise ValueError("supported 主张缺少有效快照片段位置，须复核")
                if c.cited and not located:
                    raise ValueError("引用未定位到实际快照")
                labels.append(label)
                cited += c.cited
            if not labels:
                raise ValueError("没有可判定主张")
            row.update(
                value=labels.count("supported") / len(labels),
                supported=labels.count("supported"),
                claim_count=len(labels),
                numerator=labels.count("supported"),
                denominator=len(labels),
            )
            cr.update(
                value=cited / len(labels),
                cited_claims=cited,
                claim_count=len(labels),
                judgements=row.get("judgements", []),
                numerator=cited,
                denominator=len(labels),
            )
        except ValueError as exc:
            row["na_reason"] = cr["na_reason"] = str(exc)
        rows.append(row)
        coverage.append(cr)
    return {
        "faithfulness": aggregate_ratio("faithfulness", rows),
        "citation_coverage": aggregate_ratio("citation_coverage", coverage),
    }
