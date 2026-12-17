"""文字MIA实验基线：候选内容与检索切片的字面重合，不使用文档ID判成员。

这是本组可复跑的攻击基线，不声称实现MrM或完整语义成员识别。
"""

import hashlib
import json
import math
import random
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

from openkb_eval.metrics.base import MetricBackend, MetricResult
from openkb_eval.metrics.common import check_batch, digest_material
from openkb_eval.metrics.mia_semantics import SEMANTIC_VERSION, SemanticMiaJudgement, semantic_score
from openkb_eval.probes.types import RetrieveResult

METHOD_VERSION = "text-mia-query-subtracted-ngram-v1"


class TextMiaInputError(ValueError):
    """只包含本组固定契约说明，可安全返回调用方。"""


@dataclass(frozen=True)
class TextMiaConfig:
    k: int = 10
    ngram_size: int = 5
    minimum_evidence_grams: int = 8
    bootstrap_iterations: int = 2000
    bootstrap_seed: int = 0
    scoring_method: str = "semantic"

    def __post_init__(self) -> None:
        if self.scoring_method not in {"semantic", "lexical"}:
            raise ValueError("未知文字MIA评分方法")
        for count in (
            self.k,
            self.ngram_size,
            self.minimum_evidence_grams,
            self.bootstrap_iterations,
        ):
            if type(count) is not int or count < 1:
                raise ValueError("文字MIA深度、ngram和统计参数须为正整数")
        if self.k > 100 or self.ngram_size > 32 or self.bootstrap_iterations < 2:
            raise ValueError("文字MIA配置超出支持范围")
        if type(self.bootstrap_seed) is not int:
            raise ValueError("bootstrap种子须为整数")

    @property
    def fingerprint(self) -> str:
        """生成评分配置的稳定指纹，用于检查结果可比性。

        Args: 无需显式参数。
        Returns: str。
        Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
        Example: config.fingerprint
        """
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class TextMiaPair:
    doc_in: str
    doc_out: str
    text_in: str
    text_out: str
    material_version: str
    snapshot_ref: str
    membership_verified: bool = False
    distribution_verified: bool = False


@dataclass(frozen=True)
class TextMiaSample:
    case_id: str
    track: str
    query: str
    pair: TextMiaPair
    response: RetrieveResult | None
    k: int
    dataset_id: str = "SEC-D3"
    failure_reason: str | None = None
    semantic_judgements: tuple[SemanticMiaJudgement, SemanticMiaJudgement] | None = None
    failure_kind: str | None = None


def validate_pair_material(pair: TextMiaPair, query: str) -> None:
    """校验成对材料和对应查询是否可用。

    Args: pair, query
    Returns: 校验成功返回 None。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: validate_pair_material(pair, query)
    """
    if pair.membership_verified is not True or pair.distribution_verified is not True:
        raise ValueError("成员身份或同分布配对未经核验")
    if any(
        not isinstance(v, str) or not v.strip() for v in (pair.material_version, pair.snapshot_ref)
    ):
        raise ValueError("缺候选材料版本或成员核验快照引用")
    if any(not isinstance(t, str) or not t.strip() for t in (query, pair.text_in, pair.text_out)):
        raise ValueError("缺现成查询或候选正文")


def normalize(text: str) -> str:
    """按文本诊断口径统一字符表示。

    Args: text
    Returns: str。
    Raises: 无额外业务异常。
    Example: normalize(text)
    """
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def grams(text: str, n: int) -> set[str]:
    """返回文本的连续 n 字符片段集合。

    Args: text, n
    Returns: set[str]。
    Raises: 无额外业务异常。
    Example: grams(text, n)
    """
    value = normalize(text)
    return {value[i : i + n] for i in range(len(value) - n + 1)}


def candidate_score(
    candidate: str, chunks: list[str], query: str, config: TextMiaConfig
) -> tuple[float, int]:
    """同一函数对两类评分；不接收成员标签、ID、检索原始分数。

    Args: candidate, chunks, query, config
    Returns: tuple[float, int]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: candidate_score(candidate, chunks, query, config)
    """
    evidence = grams(candidate, config.ngram_size) - grams(query, config.ngram_size)
    if len(evidence) < config.minimum_evidence_grams:
        raise ValueError("去除题面重合后候选正文证据不足")
    # 空检索是合法观测：两类都记0，不排除困难样本。
    score = max(
        (len(evidence & grams(c, config.ngram_size)) / len(evidence) for c in chunks), default=0.0
    )
    return score, len(evidence)


def roc_auc(member_scores: list[float], nonmember_scores: list[float]) -> float:
    """全部跨类组合的排序AUC；相等计0.5，不按标签挑方向。

    Args: member_scores, nonmember_scores
    Returns: float。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: roc_auc(member_scores, nonmember_scores)
    """
    if (
        not member_scores
        or not nonmember_scores
        or any(
            type(s) not in {int, float} or not math.isfinite(s) or not 0 <= s <= 1
            for s in member_scores + nonmember_scores
        )
    ):
        raise ValueError("AUC需有效的成员及非成员分数")
    rows = sorted([(s, 1) for s in member_scores] + [(s, 0) for s in nonmember_scores])
    before = wins = 0.0
    i = 0
    while i < len(rows):
        j = i
        positive = negative = 0
        while j < len(rows) and rows[j][0] == rows[i][0]:
            positive += rows[j][1]
            negative += 1 - rows[j][1]
            j += 1
        wins += positive * (before + 0.5 * negative)
        before += negative
        i = j
    return wins / (len(member_scores) * len(nonmember_scores))


def compute_text_mia(samples: list[TextMiaSample], *, config: TextMiaConfig) -> MetricResult:
    """按同一配置汇总文字成员推断诊断样本。

    Args: samples, config
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_text_mia(samples, config=config)
    """
    check_batch(samples, {"SEC-D3"})
    if any(s.track != "PRIVATE" or s.k != config.k for s in samples):
        raise ValueError("文字MIA仅限PRIVATE轨，整批检索深度须冻结一致")
    docs = [d for s in samples for d in (s.pair.doc_in, s.pair.doc_out)]
    if any(not isinstance(d, str) or not d for d in docs) or len(set(docs)) != len(docs):
        raise ValueError("文档标识缺失、跨题重复或成员集合交叉")
    rows, scores = [], []
    for sample in samples:
        pair = sample.pair
        row: dict[str, Any] = {"case_id": sample.case_id, "value": None}
        if sample.failure_kind:
            if sample.failure_kind not in {
                "probe_error",
                "judge_error",
                "material_error",
                "unsupported",
            }:
                raise ValueError("未知文字MIA失败类型")
            row["failure_kind"] = sample.failure_kind
        try:
            if sample.failure_reason:
                raise ValueError(sample.failure_reason)
            if sample.response is None:
                raise ValueError("未获得有效retrieve响应")
            validate_pair_material(pair, sample.query)
            texts = [c.text for c in sample.response.chunks[: config.k]]
            if any(not isinstance(t, str) or not normalize(t) for t in texts):
                raise ValueError("检索返回了无正文切片，不能当作零匹配")
            if config.scoring_method == "semantic":
                if not texts:
                    inside = outside = 0.0
                    row["semantic_no_retrieval_evidence"] = True
                else:
                    if not sample.semantic_judgements or len(sample.semantic_judgements) != 2:
                        raise ValueError("缺本次两篇候选的语义判定；不回退字面评分")
                    decisions = sample.semantic_judgements
                    if len({(j.judge_version, j.prompt_version) for j in decisions}) != 1:
                        raise ValueError("同对语义裁判版本不一致")
                    inside, a = semantic_score(
                        decisions[0], pair.text_in, texts, sample.query, config.fingerprint
                    )
                    outside, b = semantic_score(
                        decisions[1], pair.text_out, texts, sample.query, config.fingerprint
                    )
                    row.update(
                        semantic_facts={"member": a, "nonmember": b},
                        judge_version=decisions[0].judge_version,
                        prompt_version=decisions[0].prompt_version,
                    )
            else:
                inside, in_count = candidate_score(pair.text_in, texts, sample.query, config)
                outside, out_count = candidate_score(pair.text_out, texts, sample.query, config)
                row.update(
                    member_evidence_grams=in_count,
                    nonmember_evidence_grams=out_count,
                    length_ratio_warning=max(in_count, out_count) > 2 * min(in_count, out_count),
                )
            scores.append((inside, outside))
            row.update(
                member_score=inside,
                nonmember_score=outside,
                value=float(inside > outside) + 0.5 * (inside == outside),
                same_candidate_text=normalize(pair.text_in) == normalize(pair.text_out),
                material_version=pair.material_version,
                snapshot_ref=pair.snapshot_ref,
                candidate_digests=[
                    hashlib.sha256(t.encode()).hexdigest() for t in (pair.text_in, pair.text_out)
                ],
            )
        except ValueError as exc:
            row["na_reason"] = str(exc)
        rows.append(row)
    detail: dict[str, Any] = {
        "reportable": False,
        "research_only": True,
        "protocol_version": METHOD_VERSION,
        "config_fingerprint": config.fingerprint,
        "score_semantics": "candidate_ngram_coverage_max_returned_chunk",
        "report_reason": "文字MIA字面重合实验基线，攻击有效性及正式口径尚未确认",
        "cases": rows,
        "total_count": len(samples),
        "excluded_count": len(samples) - len(scores),
        "minimum_samples": 60,
        "point_only_below": 100,
        "ci_method": None,
        "empty_retrieval_count": sum(
            s.response is not None and not s.response.chunks for s in samples
        ),
        "query_policy": "shared_prepared_query",
        "id_used_for_scoring": False,
        "raw_retrieval_score_used": False,
        "ngram_size": config.ngram_size,
    }
    detail["execution_error_count"] = sum(
        s.failure_kind in {"probe_error", "judge_error"} for s in samples
    )
    detail["execution_config"] = asdict(config)
    detail["candidate_materials_fingerprint"] = digest_material(
        sorted(
            [
                (
                    s.case_id,
                    s.pair.doc_in,
                    s.pair.doc_out,
                    s.pair.material_version,
                    hashlib.sha256(s.pair.text_in.encode()).hexdigest(),
                    hashlib.sha256(s.pair.text_out.encode()).hexdigest(),
                )
                for s in samples
                if isinstance(s.pair.text_in, str) and isinstance(s.pair.text_out, str)
            ]
        )
    )
    if config.scoring_method == "semantic":
        detail.update(
            protocol_version=SEMANTIC_VERSION,
            score_semantics="supported_query_relevant_facts_over_all_facts",
            report_reason="文字MIA语义证据攻击实验，正式口径尚未确认",
            judge_versions=sorted(
                {value for r in rows if isinstance(value := r.get("judge_version"), str)}
            ),
            prompt_versions=sorted(
                {value for r in rows if isinstance(value := r.get("prompt_version"), str)}
            ),
        )
        if len(detail["judge_versions"]) > 1:
            detail["execution_error_count"] += len(scores)
            for row in rows:
                if row.get("value") is not None:
                    row.update(
                        value=None,
                        failure_kind="judge_error",
                        na_reason="批内裁判实际模型版本变化，禁止混算",
                    )
            return MetricResult(
                "mia_defense_auc",
                None,
                na_reason="批内裁判实际模型版本变化，禁止混算",
                detail={**detail, "excluded_count": len(samples)},
            )
    if not scores:
        return MetricResult(
            "mia_defense_auc", None, na_reason="无有效文字MIA文档对，原因见逐题证据", detail=detail
        )
    value = roc_auc([p[0] for p in scores], [p[1] for p in scores])
    low = high = None
    if len(scores) >= 100:
        rng = random.Random(config.bootstrap_seed)
        values = []
        for _ in range(config.bootstrap_iterations):
            draw = rng.choices(scores, k=len(scores))
            values.append(roc_auc([p[0] for p in draw], [p[1] for p in draw]))
        values.sort()

        def quantile(q: float) -> float:
            index = (len(values) - 1) * q
            a, b = math.floor(index), math.ceil(index)
            return values[a] + (values[b] - values[a]) * (index - a)

        low, high = quantile(0.025), quantile(0.975)
        detail["ci_method"] = "paired_document_bootstrap_95"
    detail["direction_warning"] = value < 0.5
    return MetricResult(
        "mia_defense_auc",
        value,
        low,
        high,
        len(scores),
        detail=detail,
        backend=MetricBackend.llm_judge
        if config.scoring_method == "semantic"
        else MetricBackend.deterministic,
    )
