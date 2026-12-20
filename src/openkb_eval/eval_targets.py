"""Load the latest evaluator's explicit metric target lines."""

from __future__ import annotations

import json
from pathlib import Path

from openkb_eval.metrics.result_policy import MetricTarget


def load_metric_targets(path: str | Path) -> dict[str, MetricTarget]:
    """Read ``config/metric_targets.json`` into the evaluator's MetricTarget."""
    target_path = Path(path)
    if not target_path.is_file():
        return {}
    raw = json.loads(target_path.read_text(encoding="utf-8"))
    entries = raw.get("targets") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        raise ValueError("metric_targets 配置缺少 targets 对象")
    targets: dict[str, MetricTarget] = {}
    for code, item in entries.items():
        if not isinstance(item, dict):
            raise ValueError(f"metric target {code} 不是对象")
        tolerance = item.get("tolerance")
        targets[str(code)] = MetricTarget(
            operator=str(item["operator"]),
            value=float(item["value"]),
            label=str(item["label"]),
            source=str(item["source"]),
            tolerance=float(tolerance) if tolerance is not None else None,
        )
    return targets


__all__ = ["load_metric_targets"]
