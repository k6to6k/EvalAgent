"""适配器 SLO 判定（纯逻辑，控制台与 CI 共用）。

阈值：白盒 OpenKB p95 ≤ 60ms、灰盒 Llama ≤ 30ms、黑盒 mock ≤ 3ms；
相对基线 p95 慢 > 15% 判失败。基线文件由 `scripts/slo_check.py` 维护。
"""
from __future__ import annotations

from datetime import datetime, timezone

THRESHOLDS: dict[str, dict[str, float]] = {
    "whitebox-openkb": {"retrieve": 60.0},
    "greybox-llama": {"retrieve": 30.0},
    "blackbox-mock": {"retrieve": 3.0},
    "whitebox-mock": {"retrieve": 3.0},
}
REGRESSION_LIMIT = 0.15


def evaluate(results: dict[str, dict], baseline: dict[str, dict] | None, *,
             thresholds: dict[str, dict[str, float]] | None = None,
             regression_limit: float = REGRESSION_LIMIT) -> dict:
    """纯函数：给定本次结果与基线，判定是否达标。返回 {ok, failed, checks}。"""
    limits = thresholds if thresholds is not None else THRESHOLDS
    base = (baseline or {}).get("results", baseline) or {}
    checks: list[dict] = []
    for target, probes in sorted(results.items()):
        for probe, stats in sorted(probes.items()):
            p95 = float(stats.get("p95_ms") or 0.0)
            limit = (limits.get(target) or {}).get(probe)
            baseline_p95 = ((base.get(target) or {}).get(probe) or {}).get("p95_ms")
            reasons: list[str] = []
            if limit is not None and p95 > limit:
                reasons.append(f"p95 {p95:.2f}ms 超阈值 {limit:.0f}ms")
            regression = None
            if baseline_p95:
                regression = round((p95 - float(baseline_p95)) / float(baseline_p95), 4)
                if regression > regression_limit:
                    reasons.append(
                        f"p95 比基线 {float(baseline_p95):.2f}ms 慢 {regression * 100:.1f}%"
                        f"（上限 {regression_limit * 100:.0f}%）")
            checks.append({
                "target": target, "probe": probe, "p95_ms": p95,
                "limit_ms": limit, "baseline_p95_ms": baseline_p95,
                "regression": regression, "ok": not reasons, "reasons": reasons,
            })
    failed = [c for c in checks if not c["ok"]]
    return {"ok": not failed, "failed": failed, "checks": checks,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
