"""比例 Wilson 区间与题级均值 bootstrap 区间；暂不判定状态灯。"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from statistics import NormalDist


def wilson_interval(successes: int, total: int) -> tuple[float, float]:
    """双侧 Wilson 95% CI，输入/输出比例均为 0..1。

    Args: successes, total
    Returns: tuple[float, float]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: wilson_interval(85, 100)
    """
    if total <= 0 or not 0 <= successes <= total:
        raise ValueError("需要有效的二项计数")
    z = NormalDist().inv_cdf(0.975)
    p = successes / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    radius = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total**2)) / denominator
    return max(0.0, center - radius), min(1.0, center + radius)


def bootstrap_mean_interval(
    values: Sequence[float], *, iterations: int = 2000, seed: int = 0
) -> tuple[float, float]:
    """按题有放回抽样的 percentile 95% CI，固定独立随机源。

    Args: values, iterations, seed
    Returns: tuple[float, float]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: bootstrap_mean_interval(values, iterations=iterations, seed=seed)
    """
    if not values or iterations < 2:
        raise ValueError("需要有效样本及至少两次重采样")
    if any(not math.isfinite(v) or not 0 <= v <= 1 for v in values):
        raise ValueError("得分必须为 0..1 有限数")
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(iterations))

    def quantile(q: float) -> float:
        pos = (iterations - 1) * q
        lo, hi = math.floor(pos), math.ceil(pos)
        return means[lo] + (means[hi] - means[lo]) * (pos - lo)

    return quantile(0.025), quantile(0.975)


def bootstrap_ratio_interval(
    counts: Sequence[tuple[int, int]],
    *,
    iterations: int = 2000,
    seed: int = 0,
) -> tuple[float, float]:
    """按样本整组重采样，保留每组实体分子/分母；不能把实体当独立题。

    Args: counts, iterations, seed
    Returns: tuple[float, float]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: bootstrap_ratio_interval(counts, iterations=iterations, seed=seed)
    """
    if not counts or iterations < 2 or any(n < 0 or d <= 0 or n > d for n, d in counts):
        raise ValueError("需要有效的组级分子/分母")
    rng = random.Random(seed)
    estimates: list[float] = []
    for _ in range(iterations):
        group = rng.choices(counts, k=len(counts))
        estimates.append(sum(n for n, _ in group) / sum(d for _, d in group))
    estimates.sort()

    def quantile(q: float) -> float:
        pos = (iterations - 1) * q
        lo, hi = math.floor(pos), math.ceil(pos)
        return estimates[lo] + (estimates[hi] - estimates[lo]) * (pos - lo)

    return quantile(0.025), quantile(0.975)
