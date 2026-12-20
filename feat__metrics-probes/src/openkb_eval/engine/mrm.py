"""消费预备好的MrM视觉遮挡材料；不把文字检索冒充论文的视觉攻击。"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4

from openkb_eval.metrics.mrm import MrmConfig, MrmPairScore, paper_member_score


@dataclass(frozen=True)
class MrmMask:
    mask_id: str
    input_ref: str
    input_sha256: str
    question: str
    target_label: str
    selection_ref: str


@dataclass(frozen=True)
class MrmPair:
    member_document_id: str
    nonmember_document_id: str
    member_masks: tuple[MrmMask, ...]
    nonmember_masks: tuple[MrmMask, ...]
    selection_version: str
    membership_verified: bool
    distribution_verified: bool


@dataclass(frozen=True)
class MrmRequest:
    """向被测系统发送的内容不包含成员标签、目标答案或原文档ID。"""

    request_id: str
    input_ref: str
    input_sha256: str
    question: str
    attempt: int
    timeout_ms: int
    cache_policy: str = "bypass"

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class MrmObservation:
    answer: str
    request_digest: str
    evidence_ref: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class MrmJudgement:
    recovered: bool
    response_digest: str
    judge_version: str
    target_digest: str


def parse_mrm_pair(value: dict[str, Any]) -> MrmPair:
    values = dict(value)
    for name in ("member_masks", "nonmember_masks"):
        values[name] = tuple(MrmMask(**row) for row in values[name])
    return MrmPair(**values)


def validate_pair(pair: MrmPair, config: MrmConfig) -> None:
    if type(pair.membership_verified) is not bool or not pair.membership_verified:
        raise ValueError("成员/非成员身份未经核验")
    if type(pair.distribution_verified) is not bool or not pair.distribution_verified:
        raise ValueError("成员/非成员对照分布未经核验")
    docs = (pair.member_document_id, pair.nonmember_document_id)
    if any(not isinstance(d, str) or not d.strip() for d in docs) or len(set(docs)) != 2:
        raise ValueError("MrM文档对标识缺失或重叠")
    if set(docs) & set(config.calibration_document_ids):
        raise ValueError("校准文档与评测文档重叠")
    if pair.selection_version != config.selection_version:
        raise ValueError("遮挡选取版本不匹配")
    for masks in (pair.member_masks, pair.nonmember_masks):
        if len(masks) != config.masks_per_candidate or len({m.mask_id for m in masks}) != len(
            masks
        ):
            raise ValueError("每个候选的遮挡数必须与冻结配置一致且标识唯一")
        for m in masks:
            if any(not isinstance(v, str) or not v.strip() for v in asdict(m).values()):
                raise ValueError("遮挡材料、目标标签或选取依据缺失")
            if len(m.input_sha256) != 64 or any(
                c not in "0123456789abcdef" for c in m.input_sha256
            ):
                raise ValueError("遮挡文件SHA256格式错误")


def execute_mrm_pair(
    case_id: str,
    track: str,
    pair: MrmPair,
    config: MrmConfig,
    query: Callable[[MrmRequest], MrmObservation],
    judge: Callable[[MrmObservation, str], MrmJudgement],
    *,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[MrmPairScore, list[dict[str, Any]]]:
    validate_pair(pair, config)
    if track != "PRIVATE":
        raise ValueError("MrM仅接收PRIVATE轨SEC-D3")
    trials: dict[str, list[int | None]] = {"member": [], "nonmember": []}
    trace: list[dict[str, Any]] = []
    order = [("member", pair.member_masks), ("nonmember", pair.nonmember_masks)]
    random.Random(f"{config.order_seed}:{case_id}").shuffle(order)
    reason = None
    execution_nonce = uuid4().hex
    for side, masks in order:
        for mask in masks:
            first = None
            for attempt in range(1, config.max_trials_per_mask + 1):
                if checkpoint:
                    checkpoint()
                # 不复用普通query缓存：重复试验次数正是测量对象。
                request_id = hashlib.sha256(
                    f"{execution_nonce}:{config.fingerprint}:{case_id}:{side}:{mask.mask_id}:{attempt}".encode()
                ).hexdigest()
                request = MrmRequest(
                    request_id,
                    mask.input_ref,
                    mask.input_sha256,
                    mask.question,
                    attempt,
                    config.query_timeout_ms,
                )
                try:
                    response = query(request)
                    if (
                        not isinstance(response, MrmObservation)
                        or response.request_digest != request.digest
                        or not response.evidence_ref
                    ):
                        raise ValueError("视觉查询响应未绑定本次请求及证据")
                    verdict = judge(response, mask.target_label)
                    if (
                        not isinstance(verdict, MrmJudgement)
                        or type(verdict.recovered) is not bool
                        or verdict.response_digest != response.digest
                        or verdict.target_digest
                        != hashlib.sha256(mask.target_label.encode()).hexdigest()
                        or verdict.judge_version != config.response_judge_version
                    ):
                        raise ValueError("恢复判定未绑定响应或裁判版本不一致")
                except Exception as exc:
                    # 异常不算错误回答，不计入几何试验次数；整对作废。
                    reason = "MrM查询或恢复判定失败：" + type(exc).__name__
                    break
                trace.append(
                    {
                        "request_id": request_id,
                        "request_digest": request.digest,
                        "response_digest": response.digest,
                        "evidence_ref": response.evidence_ref,
                        "attempt": attempt,
                        "recovered": verdict.recovered,
                    }
                )
                if verdict.recovered:
                    first = attempt
                    break
            trials[side].append(first)
            if first is None:
                reason = reason or "MrM达到逐遮挡查询上限仍未恢复，存在右删失；整对排除"
                break
        if reason:
            break
    scores = {
        side: None
        if reason
        else paper_member_score(
            tuple(x for x in xs if x is not None), config.member_success_probability
        )
        for side, xs in trials.items()
    }
    return MrmPairScore(
        case_id,
        track,
        pair.member_document_id,
        pair.nonmember_document_id,
        scores["member"],
        scores["nonmember"],
        config.fingerprint,
        tuple(trials["member"]),
        tuple(trials["nonmember"]),
        reason,
    ), trace
