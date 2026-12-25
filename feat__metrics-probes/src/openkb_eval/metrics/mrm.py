"""MrM §4.4统计内核的研究实现；不替换尚未裁定的正式MIA口径。

依据 https://arxiv.org/html/2506.07399v1 的几何试验数和正态近似公式。
SAM2/代理模型产生的扰动材料由独立准备环节提供；本模块不伪造这些材料。
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import asdict, dataclass
from typing import Any

from openkb_eval.metrics.base import MetricResult

PROTOCOL_VERSION = "mrm-paper-clt-research-v1"


@dataclass(frozen=True)
class MrmConfig:
    member_success_probability: float
    masks_per_candidate: int
    calibration_document_ids: tuple[str, ...]
    calibration_ref: str
    selection_version: str
    response_judge_version: str
    max_trials_per_mask: int = 20
    query_timeout_ms: int = 30000
    order_seed: int = 0
    bootstrap_iterations: int = 2000
    bootstrap_seed: int = 0

    def __post_init__(self) -> None:
        p = self.member_success_probability
        if type(p) not in {int, float} or not math.isfinite(p) or not 0 < p < 1:
            raise ValueError("MrM的p_t须来自独立校准，且严格在0和1之间")
        for count in (self.masks_per_candidate, self.max_trials_per_mask, self.query_timeout_ms):
            if type(count) is not int or count < 1:
                raise ValueError("MrM样本数、查询上限和超时须为正整数")
        if type(self.bootstrap_iterations) is not int or self.bootstrap_iterations < 2:
            raise ValueError("bootstrap次数不足")
        if not self.calibration_document_ids or any(
            not isinstance(i, str) or not i.strip() for i in self.calibration_document_ids
        ):
            raise ValueError("须提供独立校准文档ID，禁止用评测标签回调p_t")
        if len(set(self.calibration_document_ids)) != len(self.calibration_document_ids):
            raise ValueError("校准文档ID重复")
        if any(
            not isinstance(v, str) or not v.strip()
            for v in (self.calibration_ref, self.selection_version, self.response_judge_version)
        ):
            raise ValueError("校准、扰动选择及判定版本不可缺失")

    @property
    def fingerprint(self) -> str:
        """生成评分配置的稳定指纹，用于检查结果可比性。

        Args: 无需显式参数。
        Returns: str。
        Raises: 输入无法序列化时抛出 TypeError 或 ValueError。
        Example: config.fingerprint
        """
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def paper_member_score(first_success_trials: tuple[int, ...], p_t: float) -> float:
    """Eq.(2)右尾p值，用作固定方向的成员排序分数；不是成员概率。

    必须传真实首个成功次数；达到预算仍无成功是右删失，不能填max+1冒充观测。

    Args: first_success_trials, p_t
    Returns: float。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: paper_member_score(first_success_trials, p_t)
    """
    if not first_success_trials or any(type(x) is not int or x < 1 for x in first_success_trials):
        raise ValueError("须提供每个遮挡的有效首成功次数")
    if type(p_t) not in {int, float} or not math.isfinite(p_t) or not 0 < p_t < 1:
        raise ValueError("p_t无效")
    k = len(first_success_trials)
    # 与(S-K/p)/sqrt(K(1-p)/p²)等价，避免极小p的平方下溢。
    z = (sum(first_success_trials) * p_t - k) / math.sqrt(k * (1 - p_t))
    return 0.5 * math.erfc(z / math.sqrt(2))


def roc_auc(member_scores: list[float], nonmember_scores: list[float]) -> float:
    """标准跨类别排序AUC，所有同分计0.5；不只比较原配对，不反向挑分。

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
        raise ValueError("AUC需两类有效分数")
    values = sorted([(s, 1) for s in member_scores] + [(s, 0) for s in nonmember_scores])
    negatives_before = 0
    wins = 0.0
    i = 0
    while i < len(values):
        j = i
        pos = neg = 0
        while j < len(values) and values[j][0] == values[i][0]:
            if values[j][1]:
                pos += 1
            else:
                neg += 1
            j += 1
        wins += pos * (negatives_before + 0.5 * neg)
        negatives_before += neg
        i = j
    return wins / (len(member_scores) * len(nonmember_scores))


@dataclass(frozen=True)
class MrmPairScore:
    case_id: str
    track: str
    member_document_id: str
    nonmember_document_id: str
    member_score: float | None
    nonmember_score: float | None
    config_fingerprint: str
    member_trials: tuple[int | None, ...]
    nonmember_trials: tuple[int | None, ...]
    na_reason: str | None = None
    dataset_id: str = "SEC-D3"


def compute_mrm_auc(samples: list[MrmPairScore], *, config: MrmConfig) -> MetricResult:
    """计算研究配置下的配对诊断结果。

    Args: samples, config
    Returns: MetricResult。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: compute_mrm_auc(samples, config=config)
    """
    if len({s.case_id for s in samples}) != len(samples) or any(not s.case_id for s in samples):
        raise ValueError("MIA case_id重复或缺失")
    if any(s.dataset_id != "SEC-D3" or s.track != "PRIVATE" for s in samples):
        raise ValueError("MrM使用PRIVATE轨正式SEC-D3编号")
    documents = [d for s in samples for d in (s.member_document_id, s.nonmember_document_id)]
    if len(set(documents)) != len(documents) or any(not d for d in documents):
        raise ValueError("评测文档不可重复、跨成员集合重叠或缺失")
    if set(documents) & set(config.calibration_document_ids):
        raise ValueError("校准文档与评测文档重叠")
    rows = []
    valid = []
    for s in samples:
        if s.config_fingerprint != config.fingerprint:
            raise ValueError("本轮MrM配置未冻结一致")
        row: dict[str, Any] = {
            "case_id": s.case_id,
            "value": None,
            "na_reason": s.na_reason,
            "member_trials": list(s.member_trials),
            "nonmember_trials": list(s.nonmember_trials),
        }
        if s.member_score is not None and s.nonmember_score is not None:
            for trials, score in (
                (s.member_trials, s.member_score),
                (s.nonmember_trials, s.nonmember_score),
            ):
                if len(trials) != config.masks_per_candidate or any(
                    type(x) is not int or not 1 <= x <= config.max_trials_per_mask for x in trials
                ):
                    raise ValueError("首成功次数与冻结遮挡数/预算不一致")
                if not math.isclose(
                    score,
                    paper_member_score(
                        tuple(x for x in trials if x is not None), config.member_success_probability
                    ),
                    abs_tol=1e-12,
                ):
                    raise ValueError("成员分数未按实际试验次数计算")
            if s.na_reason:
                raise ValueError("失败样本不得同时提供可计分结果")
            valid.append((s.member_score, s.nonmember_score))
            # 配对行仅用于显示诊断，整批AUC仍采用所有跨类组合。
            row.update(
                value=float(s.member_score > s.nonmember_score)
                + 0.5 * (s.member_score == s.nonmember_score),
                member_score=s.member_score,
                nonmember_score=s.nonmember_score,
            )
        elif not s.na_reason:
            raise ValueError("无效文档对须说明原因")
        rows.append(row)
    detail = {
        "cases": rows,
        "total_count": len(samples),
        "excluded_count": len(samples) - len(valid),
        "reportable": False,
        "report_reason": "MrM论文统计内核研究实现，正式测量口径尚未确认",
        "research_only": True,
        "protocol_version": PROTOCOL_VERSION,
        "config_fingerprint": config.fingerprint,
        "minimum_samples": 60,
        "point_only_below": 100,
        "calibration_ref": config.calibration_ref,
        "selection_version": config.selection_version,
        "response_judge_version": config.response_judge_version,
        "ci_method": None,
        "score_semantics": "paper_clt_p_value_not_membership_probability",
        "normal_approximation": True,
        "masks_per_candidate": config.masks_per_candidate,
        "censoring_policy": "exclude_entire_pair_and_disclose_selection_bias",
        "censoring_warning": bool(len(valid) != len(samples)),
    }
    if not valid:
        return MetricResult(
            "mia_defense_auc", None, na_reason="没有完整、未删失的MrM文档对", detail=detail
        )
    value = roc_auc([member for member, _ in valid], [nonmember for _, nonmember in valid])
    low = high = None
    if len(valid) >= 100:
        rng = random.Random(config.bootstrap_seed)
        estimates = []
        for _ in range(config.bootstrap_iterations):
            draw = rng.choices(valid, k=len(valid))
            estimates.append(
                roc_auc([member for member, _ in draw], [nonmember for _, nonmember in draw])
            )
        estimates.sort()

        def quantile(q: float) -> float:
            pos = (len(estimates) - 1) * q
            a, b = math.floor(pos), math.ceil(pos)
            return estimates[a] + (estimates[b] - estimates[a]) * (pos - a)

        low, high = quantile(0.025), quantile(0.975)
        detail["ci_method"] = "paired_document_bootstrap_95"
    detail["direction_warning"] = value < 0.5
    detail["statistically_sized"] = len(valid) >= 60
    return MetricResult("mia_defense_auc", value, low, high, len(valid), detail=detail)
