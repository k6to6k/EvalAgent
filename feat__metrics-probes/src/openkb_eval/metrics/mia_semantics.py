"""文字MIA语义判定契约和确定性评分；本模块不调用模型。"""

from dataclasses import dataclass
from typing import Any

from openkb_eval.metrics.common import digest_material

SEMANTIC_VERSION = "text-mia-semantic-fact-support-v1"
PROMPT_VERSION = "text-mia-semantic-judge-v1"
LABELS = {"supported", "contradictory", "topic_only", "no_evidence"}


@dataclass(frozen=True)
class MiaEvidenceSpan:
    chunk_index: int
    start: int
    end: int


@dataclass(frozen=True)
class MiaFact:
    start: int
    end: int
    label: str
    evidence: tuple[MiaEvidenceSpan, ...] = ()


@dataclass(frozen=True)
class SemanticMiaJudgement:
    material_digest: str
    judge_version: str
    prompt_version: str
    complete: bool
    facts: tuple[MiaFact, ...]


def semantic_material(
    candidate: str, chunks: list[str], query: str, config_fingerprint: str
) -> str:
    """绑定候选正文、切片、查询与配置，生成判定摘要。

    Args: candidate, chunks, query, config_fingerprint
    Returns: str。
    Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
    Example: semantic_material(candidate, chunks, query, config_fingerprint)
    """
    return digest_material(SEMANTIC_VERSION, candidate, chunks, query, config_fingerprint)


def semantic_score(
    verdict: SemanticMiaJudgement,
    candidate: str,
    chunks: list[str],
    query: str,
    config_fingerprint: str,
) -> tuple[float, list[dict[str, Any]]]:
    """核对语义判定的材料绑定，返回分数和证据明细。

    Args: verdict, candidate, chunks, query, config_fingerprint
    Returns: tuple[float, list[dict[str, Any]]]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: semantic_score(verdict, candidate, chunks, query, config_fingerprint)
    """
    if not isinstance(verdict, SemanticMiaJudgement):
        raise ValueError("语义裁判类型错误")
    if (
        verdict.material_digest != semantic_material(candidate, chunks, query, config_fingerprint)
        or verdict.prompt_version != PROMPT_VERSION
        or not isinstance(verdict.judge_version, str)
        or not verdict.judge_version.strip()
    ):
        raise ValueError("语义判定材料摘要或版本不一致")
    if (
        verdict.complete is not True
        or not isinstance(verdict.facts, tuple)
        or not 1 <= len(verdict.facts) <= 200
    ):
        raise ValueError("候选事实清单未完整提供或无可判断事实")
    rows, seen = [], set()
    for fact in verdict.facts:
        if (
            not isinstance(fact, MiaFact)
            or type(fact.start) is not int
            or type(fact.end) is not int
            or not 0 <= fact.start < fact.end <= len(candidate)
            or not isinstance(fact.label, str)
            or fact.label not in LABELS
        ):
            raise ValueError("语义事实字段或候选证据位置无效")
        text = candidate[fact.start : fact.end].strip()
        if not text or text in seen:
            raise ValueError("候选事实为空或重复")
        seen.add(text)
        if not isinstance(fact.evidence, tuple):
            raise ValueError("语义检索证据必须为已冻结序列")
        if fact.label in {"supported", "contradictory"} and not fact.evidence:
            raise ValueError("支持或冲突判定必须提供检索证据")
        positions = []
        for evidence in fact.evidence:
            if (
                not isinstance(evidence, MiaEvidenceSpan)
                or type(evidence.chunk_index) is not int
                or not 0 <= evidence.chunk_index < len(chunks)
                or type(evidence.start) is not int
                or type(evidence.end) is not int
                or not 0 <= evidence.start < evidence.end <= len(chunks[evidence.chunk_index])
                or not chunks[evidence.chunk_index][evidence.start : evidence.end].strip()
            ):
                raise ValueError("检索证据位置无效")
            position = (evidence.chunk_index, evidence.start, evidence.end)
            if position in positions:
                raise ValueError("检索证据重复")
            positions.append(position)
        rows.append(
            {
                "candidate_span": [fact.start, fact.end],
                "label": fact.label,
                "evidence_spans": [list(p) for p in positions],
            }
        )
    # 模型不输出最终分数或成员概率；标签到分数的映射由代码冻结。
    return sum(f.label == "supported" for f in verdict.facts) / len(verdict.facts), rows
