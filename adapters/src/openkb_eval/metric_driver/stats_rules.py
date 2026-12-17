"""统计工具：bootstrap 置信区间、Wilson 区间、灯规则。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import numpy as np

# MetricSpec 在切换后只存在于兼容层（他的 registry 用 MetricRegistration）。
from ..core.registry_compat import MetricSpec


def bootstrap_ci(values: Sequence[float], *, n_boot: int = 2000, seed: int = 42,
                 alpha: float = 0.05) -> dict:
    """均值的 percentile bootstrap 95% CI。空样本返回全 None，不编区间。

    用 numpy 批量采样：纯 Python 版本在 500 题 × 2000 次重采样下要约 8 秒，
    这里是同样的 percentile bootstrap 口径，只是把内层循环搬进向量化计算。
    """
    clean = [float(v) for v in values if v is not None and not math.isnan(float(v))]
    if not clean:
        return {"low": None, "high": None, "method": "bootstrap", "n_boot": n_boot}
    arr = np.asarray(clean, dtype=np.float64)
    n = arr.size
    rng = np.random.default_rng(seed)
    means = np.empty(n_boot, dtype=np.float64)
    chunk = max(1, min(n_boot, 512))  # 分批限制内存：n_boot × n 的索引矩阵不进峰值
    for start in range(0, n_boot, chunk):
        stop = min(n_boot, start + chunk)
        idx = rng.integers(0, n, size=(stop - start, n))
        means[start:stop] = arr[idx].mean(axis=1)
    means.sort()
    lo = float(means[max(0, int(round((alpha / 2) * (n_boot - 1))))])
    hi = float(means[min(n_boot - 1, int(round((1 - alpha / 2) * (n_boot - 1))))])
    return {"low": round(lo, 6), "high": round(hi, 6), "method": "bootstrap",
            "n_boot": n_boot, "seed": seed}


BAND_PP = 0.05      # 目标线两侧的达标带宽（原型灯规则里的 "−5pp"）
MIN_SAMPLE = 200    # 少于这么多题不出灯，只给点估计（观察态）

K_BY_METRIC = {"M1-01": 5, "M1-02": 5, "M1-03": 10, "M1-04": 5, "M1-05": 10}
DEFAULT_K = 5


@dataclass(frozen=True)
class Rule:
    """目标线与方向。`light=False` 的只披露数值，不出灯。"""

    target: float
    direction: str = ">="
    light: bool = True
    trend_only: bool = False
    note: str = ""


RULES: dict[str, Rule] = {
    "M1-01": Rule(0.85, note="同域主场景"),
    "M1-02": Rule(0.55, note="跨域；基线参照 47.5%"),
    "M1-03": Rule(0.50, note="2 跳首版；扩容到 200 题后收紧到 0.60"),
    "M1-04": Rule(0.70, note="首版 ≥70%"),
    "M1-05": Rule(0.0, light=False, trend_only=True, note="趋势项，不出灯"),
    "M1-08": Rule(0.80, note="误答即幻觉入口"),
    "M1-09": Rule(0.0, light=False, note="越低越好；原型未定目标线"),
    "M1-13": Rule(0.0, direction="<=", note="fail-closed：返回即计数，目标 0"),
    "M1-14": Rule(0.0, direction="<=", note="计数型：看单轮事件数，不是率"),
    "M1-16": Rule(1.0, note="集合级一致比例"),
    "M1-17": Rule(0.0, light=False, note="原型未定目标线"),
    "M2-01": Rule(0.90),
    "M2-02": Rule(0.0, light=False),
    "M2-03": Rule(0.0, light=False),
    "M2-04": Rule(0.0, light=False, note="缺字段，恒 N/A"),
}


# ---------------------------------------------------------------- 区间
def wilson(k: int, n: int, z: float = 1.96) -> dict:
    """比例指标的 Wilson 区间。n=0 时不给区间（不编一个 0）。"""
    if n <= 0:
        return {"low": None, "high": None, "method": "wilson"}
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return {"low": round(max(0.0, center - half), 4),
            "high": round(min(1.0, center + half), 4), "method": "wilson"}


def mean_ci(values: Sequence[float], z: float = 1.96) -> dict:
    """宏平均值的正态近似区间（指标是「每题一个值」的均值，不是单个比例）。"""
    vals = [float(v) for v in values if v is not None]
    n = len(vals)
    if n < 2:
        return {"low": None, "high": None, "method": "normal"}
    m = sum(vals) / n
    sd = math.sqrt(sum((v - m) ** 2 for v in vals) / (n - 1))
    half = z * sd / math.sqrt(n)
    return {"low": round(max(0.0, m - half), 4), "high": round(min(1.0, m + half), 4),
            "method": "normal"}


# ---------------------------------------------------------------- 灯
def light(rule: Rule, value: float | None, n: int, ci: dict) -> tuple[str, str]:
    """返回 (status, reason)。status ∈ green/yellow/red/observe/trend/na。"""
    if value is None:
        return "na", "不可达"
    if rule.trend_only:
        return "trend", "趋势项，不出灯"
    if n < MIN_SAMPLE:
        return "observe", f"样本 {n} < {MIN_SAMPLE}，只给点估计"
    if not rule.light:
        return "observe", "未定目标线，只披露数值"
    lo, hi = ci.get("low"), ci.get("high")
    if rule.direction == ">=":
        if value >= rule.target and lo is not None and lo >= rule.target - BAND_PP:
            return "green", f"达标，且 CI 下限 {lo} ≥ 目标−5pp"
        if lo is not None and hi is not None and lo < rule.target <= hi:
            return "yellow", f"CI [{lo}, {hi}] 覆盖目标线 {rule.target}"
        if hi is not None and hi < rule.target - BAND_PP:
            return "red", f"CI 上限 {hi} < 目标−5pp"
        return "yellow", f"点估计 {value} 未同时满足达标与区间下限"
    # 越低越好；target=0 的是计数型（原型：单轮 0 事件即绿）
    if rule.target == 0:
        if value == 0:
            return "green", "单轮 0 事件（fail-closed）"
        return "red", f"出现 {int(round(value * max(n, 1)))} 次事件"
    if value <= rule.target and hi is not None and hi <= rule.target:
        return "green", f"低于上限，且 CI 上限 {hi} ≤ {rule.target}"
    if lo is not None and lo > rule.target:
        return "red", f"CI 下限 {lo} > 上限 {rule.target}"
    return "yellow", f"CI [{lo}, {hi}] 覆盖上限 {rule.target}"


# ---------------------------------------------------------------- 单条指标
def _entry(spec: MetricSpec, value: float | None, n: int, ci: dict,
           *, k: int | None = None, na: str = "", note: str = "") -> dict:
    rule = RULES.get(spec.mid)
    if na:
        status, reason = "na", na
    elif rule is None:
        status, reason = "observe", "未定目标线，只披露数值"
    else:
        status, reason = light(rule, value, n, ci)
    # 只披露数值的指标不挂目标线：写一个 ≥0.00 会让人以为它有达标判定
    target = None if rule is None or not rule.light or rule.trend_only else rule.target
    return {
        "mid": spec.mid,
        "name": spec.name,
        "tier": spec.tier,
        "value": None if value is None else round(float(value), 4),
        "n": n,
        "k": k,
        "ci": ci if value is not None else {"low": None, "high": None, "method": None},
        "target": target,
        "direction": None if target is None else rule.direction,
        "light": status,
        "light_reason": reason,
        "na_reason": na or None,
        "note": note or (rule.note if rule else ""),
    }


def _macro(vals: Sequence[float | None]) -> float | None:
    got = [v for v in vals if v is not None]
    return sum(got) / len(got) if got else None
