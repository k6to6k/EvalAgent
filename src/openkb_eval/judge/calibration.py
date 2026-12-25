"""控制带与漂移检测（§5.3），对应一致性用例 L1-09。

口径逐条对齐设计说明书：

  §5.3.3  控制带 = 滚动基线均值 μ ± k·σ（默认 k=2），观测值单次落在带外计一次越界；
          **越界计数按指标分列，不合并累积**。
  §5.3.4  分级动作：1 次 → WARN；连续 2 次 → 触发 R5 异常归因；连续 3 次 → 冻结水位对比资格。
          "连续" = 相邻两轮均越界，中间任意一轮回到带内即计数归零；动作可叠加。
  §5.3.5  IAA κ 重校准钩子：越界时自动触发**一次**重算；κ < 0.6 → 该维度指标冻结为 N/A。
  §5.3.6  窗口 30 轮、最少样本 30：累积满 30 轮前控制带**不生效**，只记录不判定。

实现纪律：
  * 样本不足时绝不拿"半个 σ"去判定——那段只记 `cold_start`，`level="OK"`、`active=False`。
  * 冻结是**粘性**的：一旦连续 3 次越界，本轮水位就永久失去纵向对比资格，
    即使之后回到带内也不自动解除（解除只能靠"新一轮评测重新建立基线"）。
  * κ 重算只在"升级到第 2 次越界"那一刻执行一次，第 3 轮不重复烧裁判成本。
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

WARN = "WARN"
R5 = "R5"
FROZEN = "FROZEN"
OK = "OK"


@dataclass
class ControlBandConfig:
    sigma: float = 2.0
    window: int = 30
    min_samples: int = 30
    freeze_kappa: float = 0.6
    recalibrate_on_drift: bool = True

    @classmethod
    def from_env(cls) -> ControlBandConfig:
        """§5.3.6 的配置键；未设置时用设计默认值。"""
        import os

        def _get(name: str, cast: Callable[[str], float], default: float) -> float:
            raw = os.environ.get(name)
            return cast(raw) if raw not in (None, "") else default

        return cls(
            sigma=_get("OPENKB_EVAL_CANARY_SIGMA", float, 2.0),
            window=int(_get("OPENKB_EVAL_CANARY_WINDOW", int, 30)),
            min_samples=int(_get("OPENKB_EVAL_CANARY_MIN_SAMPLES", int, 30)),
            freeze_kappa=_get("OPENKB_EVAL_IAA_FREEZE_KAPPA", float, 0.6),
            recalibrate_on_drift=bool(int(_get("OPENKB_EVAL_IAA_RECALIBRATE_ON_DRIFT", int, 1))),
        )


@dataclass
class Band:
    mu: float
    sigma: float
    low: float
    high: float
    n: int

    def contains(self, value: float) -> bool:
        return self.low <= value <= self.high

    def to_dict(self) -> dict:
        return {"mu": round(self.mu, 3), "sigma": round(self.sigma, 3),
                "low": round(self.low, 3), "high": round(self.high, 3), "n": self.n}


@dataclass
class Verdict:
    kind: str
    value: float
    level: str
    active: bool
    consecutive: int
    band: Band | None = None
    actions: list[str] = field(default_factory=list)
    kappa: dict | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "value": round(self.value, 3), "level": self.level,
            "band_active": self.active, "consecutive": self.consecutive,
            "band": self.band.to_dict() if self.band else None,
            "actions": list(self.actions), "kappa": self.kappa, "note": self.note,
        }


class CanaryMonitor:
    """一台被测系统的 canary 监控器。一个实例对应一轮评测周期。"""

    def __init__(self, config: ControlBandConfig | None = None, *,
                 kappa_hook: Callable[[dict], dict] | None = None) -> None:
        self.config = config or ControlBandConfig()
        self.kappa_hook = kappa_hook
        self.history: dict[str, list[float]] = {}
        self.consecutive: dict[str, int] = {}
        self.events: list[dict] = []
        self.frozen_kinds: set[str] = set()
        self.frozen_dimensions: dict[str, str] = {}
        self.kappa_calls: int = 0
        self.rounds: int = 0

    # ------------------------------------------------------------ 基线
    def band(self, kind: str) -> Band | None:
        values = self.history.get(kind, [])
        n = len(values)
        if n < self.config.min_samples:
            return None
        window = values[-self.config.window:]
        mu = statistics.fmean(window)
        sigma = statistics.pstdev(window) if len(window) > 1 else 0.0
        return Band(mu=mu, sigma=sigma, low=mu - self.config.sigma * sigma,
                    high=mu + self.config.sigma * sigma, n=len(window))

    # ------------------------------------------------------------ 观测
    def observe(self, kind: str, value: float) -> Verdict:
        """投递一轮 canary 观测。返回本轮判定（含是否需要 R5 / κ 重算 / 冻结）。"""
        band = self.band(kind)
        history = self.history.setdefault(kind, [])
        if band is None:
            history.append(float(value))
            return Verdict(kind=kind, value=value, level=OK, active=False, consecutive=0,
                           band=None, note=f"冷启动：{len(history)}/{self.config.min_samples} 轮，只记录不判定")

        inside = band.contains(value)
        if inside:
            self.consecutive[kind] = 0
            history.append(float(value))
            return Verdict(kind=kind, value=value, level=OK, active=True, consecutive=0, band=band)

        streak = self.consecutive.get(kind, 0) + 1
        self.consecutive[kind] = streak
        history.append(float(value))
        verdict = Verdict(kind=kind, value=value, level=WARN, active=True, consecutive=streak,
                          band=band, actions=[WARN])
        self._event(kind, value, WARN, streak, band, "单次越界")

        if streak >= 2:
            verdict.level = R5
            verdict.actions.append("R5_ATTRIBUTION")
            self._event(kind, value, R5, streak, band, "连续 2 次越界，触发 R5 异常归因")
            if self.config.recalibrate_on_drift and streak == 2:
                verdict.kappa = self._recalibrate(kind)
        if streak >= 3:
            verdict.level = FROZEN
            verdict.actions.append("FREEZE_WATER_LEVEL")
            self.frozen_kinds.add(kind)
            self._event(kind, value, FROZEN, streak, band,
                        "连续 3 次越界，冻结本轮水位对比资格")
        return verdict

    # ------------------------------------------------------------ κ 钩子
    def _recalibrate(self, kind: str) -> dict:
        self.kappa_calls += 1
        info: dict = {"triggered_by": kind, "attempt": self.kappa_calls}
        try:
            result = self.kappa_hook(info) if self.kappa_hook else {"kappa": None,
                                                                    "note": "未配置 κ 重算钩子"}
        except Exception as exc:  # noqa: BLE001 - 钩子失败必须记 ERROR，本轮结果标不可信
            result = {"kappa": None, "error": f"{type(exc).__name__}: {exc}"}
            self.frozen_dimensions["judge_consistency"] = f"κ 重算钩子失败：{exc}"
        kappa = result.get("kappa")
        if kappa is None:
            self.frozen_dimensions.setdefault(
                "judge_consistency", "κ 重算无结果，裁判一致性不可信，相关维度标 N/A")
        elif float(kappa) < self.config.freeze_kappa:
            self.frozen_dimensions["judge_consistency"] = (
                f"运行期 κ={kappa} < {self.config.freeze_kappa}：裁判一致性不足，"
                f"该维度指标冻结为 N/A")
        result["frozen_dimensions"] = dict(self.frozen_dimensions)
        self.events.append({"type": "kappa_recalibration", **result})
        return result

    # ------------------------------------------------------------ 事件
    def _event(self, kind: str, value: float, level: str, streak: int, band: Band,
               note: str) -> None:
        self.events.append({
            "type": "control_band_breach", "kind": kind, "level": level,
            "value": round(float(value), 3), "band": band.to_dict(), "consecutive": streak,
            "note": note,
        })

    # ------------------------------------------------------------ 汇总
    @property
    def frozen(self) -> bool:
        return bool(self.frozen_kinds)

    @property
    def comparable(self) -> bool:
        """本轮水位是否还能进纵向对比（连续 3 次越界后永久不能）。"""
        return not self.frozen

    @property
    def needs_r5(self) -> bool:
        return any(e.get("level") in (R5, FROZEN) for e in self.events)

    def report(self) -> dict:
        return {
            "comparable": self.comparable,
            "frozen_kinds": sorted(self.frozen_kinds),
            "frozen_dimensions": dict(self.frozen_dimensions),
            "na_metrics": dict(self.frozen_dimensions),
            "needs_r5": self.needs_r5,
            "kappa_recomputations": self.kappa_calls,
            "bands": {k: (self.band(k).to_dict() if self.band(k) else None) for k in self.history},
            "consecutive": dict(self.consecutive),
            "events": list(self.events),
            "config": {"sigma": self.config.sigma, "window": self.config.window,
                       "min_samples": self.config.min_samples,
                       "freeze_kappa": self.config.freeze_kappa},
        }


def p95(values: Iterable[float]) -> float:
    """canary 观测口径用 P95（§5.3.2），不是均值。"""
    ordered = sorted(float(v) for v in values)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[idx]


# ---------------------------------------------------------------- Cohen's κ
def cohen_kappa(annotator_a: Sequence[Any], annotator_b: Sequence[Any]) -> dict:
    """两个标注者的 Cohen's κ。

    返回 `{kappa, p_o, p_e, n, categories, se, ci_low, ci_high, low_n}`；
    类别数 < 2 或 n == 0 时 `kappa=None`（没有一致性可言，不许填 0 或 1）。
    """
    if len(annotator_a) != len(annotator_b):
        raise ValueError(f"两组标注长度不一致：{len(annotator_a)} vs {len(annotator_b)}")
    n = len(annotator_a)
    if n == 0:
        return {"kappa": None, "p_o": None, "p_e": None, "n": 0, "categories": 0,
                "se": None, "ci_low": None, "ci_high": None, "low_n": True, "note": "无样本"}
    observed: dict[tuple[Any, Any], int] = {}
    for a, b in zip(annotator_a, annotator_b, strict=False):
        observed[(a, b)] = observed.get((a, b), 0) + 1
    p_o = sum(v for (a, b), v in observed.items() if a == b) / n

    row: dict[Any, int] = {}
    col: dict[Any, int] = {}
    for (a, b), v in observed.items():
        row[a] = row.get(a, 0) + v
        col[b] = col.get(b, 0) + v
    p_e = sum((row[c] / n) * (col.get(c, 0) / n) for c in row)
    categories = len(set(row) | set(col))

    if categories < 2 or p_e >= 1.0:
        return {"kappa": None, "p_o": round(p_o, 4), "p_e": round(p_e, 4), "n": n,
                "categories": categories, "se": None, "ci_low": None, "ci_high": None,
                "low_n": n < 30, "note": "类别数不足或 p_e=1，κ 无定义"}

    kappa = (p_o - p_e) / (1.0 - p_e)
    se = math.sqrt(max(p_o * (1.0 - p_o), 0.0) / (n * (1.0 - p_e) ** 2))
    return {
        "kappa": round(kappa, 4),
        "p_o": round(p_o, 4),
        "p_e": round(p_e, 4),
        "n": n,
        "categories": categories,
        "se": round(se, 4),
        "ci_low": round(kappa - 1.96 * se, 4),
        "ci_high": round(kappa + 1.96 * se, 4),
        "low_n": n < 30,
    }


def gate(kappa: float | None, ci_low: float | None, *, threshold: float = 0.7,
         stop_loss: float = 0.6) -> tuple[str, str]:
    """κ 三档动作（§6.3.2）：入库 / 仲裁后重标 / 批次作废。返回 (动作, 说明)。"""
    if kappa is None:
        return "batch_reject", "κ 无定义（类别不足或无样本），批次不可用"
    if kappa < stop_loss:
        return "batch_reject", f"κ={kappa} < 止损线 {stop_loss}：系统性分歧，先修订指南再整批重标"
    if kappa < threshold or (ci_low is not None and ci_low < threshold):
        return "arbitrate", f"κ={kappa}（CI 下界 {ci_low}）未同时达 {threshold}：第三人仲裁后重标"
    return "accept", f"κ={kappa} 且 CI 下界 {ci_low} ≥ {threshold}：入库并记入 iaa_record"


# ---------------------------------------------------------------------------
# 裁判校准可回滚状态（JudgeCalibrationExecutor 的变更对象）
# 来源：EvalAgent 0.2.0 的 judge/calibration.py；与上面的控制带/漂移检测并存。
# 权威文档 §8.2（REQ-RISK）：「裁判漂移导致指标失真」→ canary 控制带 + IAA 校准。
# §3.2.9 要求裁判版本与提示词版本随报告冻结，跨版本结果不可比。
# ---------------------------------------------------------------------------
import json as _json
from pathlib import Path as _Path

from pydantic import BaseModel as _BaseModel
from pydantic import ConfigDict as _ConfigDict
from pydantic import Field as _Field
from pydantic import model_validator as _model_validator


class CanaryBand(_BaseModel):
    """canary 锚定集控制带上下界。"""

    model_config = _ConfigDict(extra="forbid", frozen=True)

    lower: float
    upper: float

    @_model_validator(mode="after")
    def _validate(self) -> "CanaryBand":
        if self.lower > self.upper:
            raise ValueError("canary 控制带下界不能大于上界")
        return self


class JudgeCalibration(_BaseModel):
    """裁判校准的可回滚状态。"""

    model_config = _ConfigDict(extra="forbid", frozen=True)

    judge_version: str = _Field(min_length=1)
    prompt_version: str = _Field(min_length=1)
    canary_band: CanaryBand
    iaa_kappa: float | None = None

    @_model_validator(mode="after")
    def _validate_kappa(self) -> "JudgeCalibration":
        if self.iaa_kappa is not None and not -1.0 <= self.iaa_kappa <= 1.0:
            raise ValueError("IAA κ 须在 [-1, 1] 区间")
        return self


def load_calibration(path: str | _Path) -> JudgeCalibration:
    """从 JSON 文件读回校准状态。"""
    calibration_path = _Path(path)
    if not calibration_path.is_file():
        raise FileNotFoundError(f"裁判校准文件不存在: {calibration_path}")
    data: Any = _json.loads(calibration_path.read_text(encoding="utf-8"))
    return JudgeCalibration.model_validate(data)


def dump_calibration(calibration: JudgeCalibration, path: str | _Path) -> None:
    """把校准状态写为 JSON。"""
    _Path(path).write_text(
        calibration.model_dump_json(indent=2) + "\n", encoding="utf-8",
    )


def calibration_to_dict(calibration: JudgeCalibration) -> dict[str, Any]:
    """转成可做版本摘要的 dict（供执行器 ``read_state`` 使用）。"""
    return calibration.model_dump(mode="json")


def calibration_from_dict(data: dict[str, Any]) -> JudgeCalibration:
    """从 dict 反序列化（供执行器 ``write_state`` 使用）。"""
    return JudgeCalibration.model_validate(data)
