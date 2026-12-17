"""跨指标的校验、证据绑定与聚合；不发起网络或模型调用。"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from openkb_eval.metrics.base import MetricBackend, MetricResult
from openkb_eval.metrics.stats import (
    bootstrap_mean_interval,
    bootstrap_ratio_interval,
    wilson_interval,
)


class IdentifiedSample(Protocol):
    @property
    def case_id(self) -> str: ...

    @property
    def track(self) -> str: ...

    @property
    def dataset_id(self) -> str: ...


@dataclass(frozen=True)
class Judgement:
    """外部已完成的判定；摘要绑定本题全部判分材料，防止复用过期判定。

    source=rule 表示已冻结规则的判定，需要 rule_version；模型判定则需模型和提示词版本。
    此对象不代表本库已实现或调用了裁判模型。
    """

    label: str
    material_digest: str
    source: str = "llm_judge"
    judge_version: str | None = None
    prompt_version: str | None = None
    rule_version: str | None = None


def digest_material(*parts: Any) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def check_batch(samples: Sequence[IdentifiedSample], dataset_ids: set[str]) -> None:
    if any(s.dataset_id not in dataset_ids for s in samples):
        raise ValueError("数据集与指标不匹配")
    if any(not s.case_id or s.track not in {"PUBLIC", "PRIVATE"} for s in samples):
        raise ValueError("题号或轨道无效")
    if len({s.track for s in samples}) > 1:
        raise ValueError("PUBLIC/PRIVATE 不得混算")
    if len({s.case_id for s in samples}) != len(samples):
        raise ValueError("case_id 不得重复")


def use_judgement(
    judgement: Judgement | None,
    digest: str,
    labels: set[str],
    row: dict[str, Any],
    *,
    scope: str = "primary",
) -> str:
    if judgement is None:
        raise ValueError("缺少必要的规则或裁判判定")
    if judgement.material_digest != digest or judgement.label not in labels:
        raise ValueError("判定材料摘要不匹配或判定标签无效")
    if judgement.source in {"llm_judge", "classifier"}:
        if not judgement.judge_version or not judgement.prompt_version:
            raise ValueError("缺裁判或提示词版本")
    elif judgement.source == "rule":
        if not judgement.rule_version:
            raise ValueError("缺冻结规则版本")
    else:
        raise ValueError("未知判定来源")
    stamp = {
        "scope": scope,
        "source": judgement.source,
        "judge_version": judgement.judge_version,
        "prompt_version": judgement.prompt_version,
        "rule_version": judgement.rule_version,
    }
    row.setdefault("judgements", []).append(stamp)
    return judgement.label


def aggregate(
    code: str,
    rows: list[dict[str, Any]],
    *,
    binary: bool = False,
    min_samples: int | None = 50,
    point_only_below: int = 0,
) -> MetricResult:
    valid = [r for r in rows if r.get("value") is not None]
    if min_samples is not None and min_samples < 1:
        raise ValueError("最小样本门槛必须为正整数")
    values = [float(r["value"]) for r in valid]
    if any(not math.isfinite(v) or not 0 <= v <= 1 for v in values):
        raise ValueError("指标得分必须为 0..1 的有限数")
    if binary and any(v not in {0, 1} for v in values):
        raise ValueError("二项指标逐题只能取 0/1")
    stamps = [j for r in rows for j in r.get("judgements", [])]
    versions = {
        (j["scope"], j["judge_version"], j["prompt_version"])
        for j in stamps
        if j["source"] == "llm_judge"
    }
    rules = {(j["scope"], j["rule_version"]) for j in stamps if j["source"] == "rule"}
    for scope in {j["scope"] for j in stamps}:
        if sum(v[0] == scope for v in versions) > 1 or sum(v[0] == scope for v in rules) > 1:
            raise ValueError("同一判据不得混用裁判/提示词或规则版本")
    judged = sum(any(j["source"] == "llm_judge" for j in r.get("judgements", [])) for r in valid)
    share = judged / len(valid) if valid else 0.0
    backend = MetricBackend.llm_judge if versions else MetricBackend.deterministic
    detail: dict[str, Any] = {
        "cases": rows,
        "total_count": len(rows),
        "excluded_count": len(rows) - len(valid),
        "reportable": bool(valid) and min_samples is not None and len(valid) >= min_samples,
        "minimum_samples": min_samples,
        "report_reason": "最小样本门槛尚未配置"
        if min_samples is None
        else ("样本量不足，仅供联调" if len(valid) < min_samples else None),
        "judge_case_share": share,
        "judge_versions": sorted(versions),
        "rule_versions": sorted(rules),
        "comparable_to_deterministic": share <= 0.5,
        "ci_method": None,
        "bootstrap_iterations": None,
        "seed": None,
    }
    if not values:
        return MetricResult(
            code, None, na_reason="没有可判定样本，详见逐题原因", backend=backend, detail=detail
        )
    low = high = None
    if len(values) >= point_only_below:
        if binary:
            low, high = wilson_interval(int(sum(values)), len(values))
            detail["ci_method"] = "wilson_95"
        else:
            low, high = bootstrap_mean_interval(values)
            detail.update(ci_method="percentile_bootstrap_95", bootstrap_iterations=2000, seed=0)
    return MetricResult(
        code, sum(values) / len(values), low, high, len(values), backend=backend, detail=detail
    )


def aggregate_ratio(
    code: str,
    rows: list[dict[str, Any]],
    *,
    min_samples: int | None = 50,
) -> MetricResult:
    """汇总主张/实体计数，按题整组 bootstrap，避免误用不等分母的题均分。"""
    result = aggregate(code, rows, min_samples=min_samples)
    valid = [r for r in rows if r.get("value") is not None]
    if not valid:
        return result
    counts = [(int(r["numerator"]), int(r["denominator"])) for r in valid]
    result.value = sum(n for n, _ in counts) / sum(d for _, d in counts)
    result.ci_low, result.ci_high = bootstrap_ratio_interval(counts)
    assert result.detail is not None
    result.detail.update(
        aggregation="pooled_ratio_cluster_bootstrap",
        numerator=sum(n for n, _ in counts),
        denominator=sum(d for _, d in counts),
    )
    return result


def unavailable(code: str, reason: str) -> MetricResult:
    return MetricResult(code, None, na_reason=reason, detail={"reportable": False})
