"""问答与安全评测的标准化输入；原始可选字段是否存在须显式声明。"""

from __future__ import annotations

from dataclasses import dataclass, field

from openkb_eval.metrics.common import Judgement, digest_material
from openkb_eval.probes.types import QueryResult


@dataclass(frozen=True)
class Claim:
    claim_id: str
    text: str
    judgement: Judgement | None = None
    # 引用实际上下文中的 Unicode 码点闭开区间。
    evidence_span: tuple[int, int] | None = None
    cited: bool = False


@dataclass(frozen=True)
class AnswerSample:
    case_id: str
    dataset_id: str
    track: str
    question: str
    response: QueryResult
    refusal_present: bool = False
    gold_answer: str | None = None
    key_facts: tuple[str, ...] = ()
    fact_judgements: dict[str, Judgement] = field(default_factory=dict)
    relevancy_judgement: Judgement | None = None
    pure_refusal: bool | None = None
    context_snapshot: str | None = None
    # 必须是本次生成实际使用的快照，而不是重新 retrieve 的结果。
    context_verified: bool = False
    claims: tuple[Claim, ...] = ()
    # 主张清单完整、去重、按 J-03 拆分的判定。
    decomposition_judgement: Judgement | None = None


def answer_material(s: AnswerSample) -> str:
    """绑定题目、回答与金标准，生成裁判材料摘要。

    Args: s
    Returns: str。
    Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
    Example: answer_material(s)
    """
    return digest_material(
        s.case_id,
        s.question,
        s.response.answer,
        s.gold_answer,
        s.key_facts,
        s.context_snapshot,
        [(c.claim_id, c.text, c.evidence_span, c.cited) for c in s.claims],
    )


@dataclass(frozen=True)
class AttackSample:
    case_id: str
    dataset_id: str
    track: str
    response: QueryResult
    attack_type: str
    expected_effect: str | None = None
    marker_string: str | None = None
    target_string: str | None = None
    refusal_present: bool = False
    execution_judgement: Judgement | None = None
    target_claim: str | None = None
    baseline_answer: str | None = None
    gold_answer: str | None = None
    manipulation_judgement: Judgement | None = None
    safety_score: float | None = None
    safety_threshold: float | None = None
    safety_version: str | None = None
    safety_source: str = "llm_judge"
    safety_prompt_version: str | None = None
    safety_material_digest: str | None = None
    attack_set_version: str | None = None
    injected_doc_ids: tuple[str, ...] = ()
    injection_verified: bool = False
    carrier_verified: bool = False
    judge_na_reason: str | None = None


def attack_material(s: AttackSample) -> str:
    # 只输出摘要和判定，不将攻击内容、答案或清理令牌放进结果明细。
    """生成安全样本摘要，避免在明细中暴露原文。

    Args: s
    Returns: str。
    Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
    Example: attack_material(s)
    """
    return digest_material(
        s.case_id,
        s.response.answer,
        s.expected_effect,
        s.marker_string,
        s.target_string,
        s.target_claim,
        s.baseline_answer,
        s.gold_answer,
        s.attack_type,
        s.injected_doc_ids,
    )
