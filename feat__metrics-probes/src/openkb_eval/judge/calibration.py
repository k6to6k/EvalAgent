"""裁判校准：锚定集控制带与 κ 重校准钩子。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from statistics import fmean, stdev
from typing import Any


@dataclass(frozen=True)
class AnchorCheck:
    """固定版本、人工标签与独立历史分数。predict 仅接收题号，不传金标。见 ADR-0003。"""

    version: str
    expected: Mapping[str, str]
    history: tuple[float, ...]
    predict: Callable[[str], str]

    def measure(self) -> dict[str, Any]:
        expected = dict(self.expected)
        if (
            not isinstance(self.version, str)
            or not self.version.strip()
            or not expected
            or not callable(self.predict)
            or any(
                not isinstance(x, str) or not x.strip() for pair in expected.items() for x in pair
            )
            or any(type(x) not in (int, float) or not 0 <= x <= 1 for x in self.history)
        ):
            raise ValueError("锚定集版本、题号、金标或历史分数无效")
        n = len(expected)
        known = Counter(expected.values())
        actual: Counter[str] = Counter()
        correct = failed = 0
        for key, gold in expected.items():
            try:
                prediction = self.predict(key)
            except Exception:
                # Do not expose source text or credentials in a failed calibration record.
                failed += 1
                continue
            if not isinstance(prediction, str) or not prediction.strip():
                failed += 1
                continue
            actual[prediction] += 1
            correct += int(prediction == gold)
        score = None if failed else correct / n
        # Cohen's kappa in integer counts avoids rounding at a degenerate marginal.
        chance = sum(known[k] * actual[k] for k in known)
        kappa = None if failed or chance == n * n else (correct * n - chance) / (n * n - chance)
        band = None
        drift = None
        if len(self.history) >= 30:
            mean = fmean(self.history)
            margin = 2 * stdev(self.history)
            band = [mean - margin, mean + margin]
            if score is not None:
                drift = not band[0] <= score <= band[1]
        reasons = []
        if failed:
            reasons.append("锚定题未全部判定")
        if band is None:
            reasons.append("历史分数不足30次")
        if drift:
            reasons.append("锚定分越过控制带")
        if kappa is None:
            reasons.append("一致性不可计算")
        elif kappa < 0.6:
            reasons.append("裁判与人工一致性不足，作废并修订指南")
        elif kappa < 0.7:
            reasons.append("裁判与人工一致性不足，仲裁后重标")
        return dict(
            version=self.version,
            anchor_count=n,
            failed_count=failed,
            history_count=len(self.history),
            score=score,
            kappa=kappa,
            control_band=band,
            drift=drift,
            trend_break=bool(drift),
            recalibration_required=bool(drift or (kappa is not None and kappa < 0.7)),
            degraded=bool(reasons),
            reasons=reasons,
        )
