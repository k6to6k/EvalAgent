"""R1 本地门禁：把已归档批次送进 CI gate，并交给报告中心归档。

门禁目标与历史基线不是本仓可自行编造的数据：没有提供目标时按
``ci_gate`` 的规则返回 inconclusive，不把观测值当成通过。目标配置可引用
``metric_run_id``（如 ``recall_in_domain:QA-D1``）或指标编号。
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from openkb_eval.core.registry import default_registry
from openkb_eval.metrics.result_policy import MetricTarget
from openkb_eval.pipeline.scheduler import ci_gate

Row = dict[str, Any]


def _inferred_level(results: tuple[Row, ...]) -> str | None:
    levels = {
        str((row.get("provenance") or {}).get("trigger_level"))
        for row in results
        if (row.get("provenance") or {}).get("trigger_level")
    }
    return next(iter(levels)) if len(levels) == 1 else None


def _baseline_rows(rows: Any, source: str) -> dict[str, Row]:
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{source}须包含非空的结果列表")
    result: dict[str, Row] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{source}须包含对象结果")
        if not isinstance(row.get("metric_run_id"), str) or not row["metric_run_id"]:
            # RUN 里 N/A 行可能没有分项 ID；基线只按有 ID 的分项匹配。
            continue
        if row["metric_run_id"] in result:
            raise ValueError(f"{source}包含重复分项")
        result[row["metric_run_id"]] = row
    if not result:
        raise ValueError(f"{source}须包含有分项 ID 的结果")
    return result


def load_baseline(
    store: Any,
    *,
    batch_id: str | None = None,
    path: str | Path | None = None,
) -> dict[str, Row] | None:
    """读取正式历史基线。可以来自档案批次，也可以来自 RUN JSON 文件。"""
    if batch_id is not None and path is not None:
        raise ValueError("历史基线只能指定批次或文件之一")
    if batch_id is not None:
        run = store.load_run(batch_id)
        if not run:
            raise ValueError("历史基线批次不存在")
        return _baseline_rows(run.get("results") or [], "历史基线批次")
    if path is not None:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if isinstance(data, Mapping):
            rows = data.get("results")
            if rows is None:
                rows = data.get("metrics")
            return _baseline_rows(rows, "历史基线文件")
        raise ValueError("历史基线文件须为对象")
    return None


def target_configs(config: Mapping[str, Any], required_codes: set[str]) -> dict[str, MetricTarget]:
    """把 JSON 目标配置转换为 ``MetricTarget``，并拒绝未知指标。"""
    if not isinstance(config, Mapping):
        raise ValueError("门禁目标须为对象")
    result: dict[str, MetricTarget] = {}
    for key, value in config.items():
        if not isinstance(key, str) or not key:
            raise ValueError("门禁目标键须为指标编号或分项 ID")
        if key.partition(":")[0] not in required_codes:
            raise ValueError("门禁目标含未知指标")
        if isinstance(value, MetricTarget):
            target = value
        elif isinstance(value, Mapping):
            try:
                target = MetricTarget(**dict(value))
            except (TypeError, ValueError) as exc:
                raise ValueError("门禁目标字段不合法") from exc
        else:
            raise ValueError("门禁目标值须为对象")
        result[key] = target
    return result


def build_gate(
    store: Any,
    batch_id: str,
    *,
    required_codes: set[str] | None = None,
    level: str | None = None,
    targets: Mapping[str, Any] | None = None,
    baseline_batch: str | None = None,
    baseline_file: str | Path | None = None,
    max_regression: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Row] | None]:
    """构造批次门禁；返回 ``(gate, baseline_rows)``。

    带档位信息的批次默认按该档位的正式合同清单做门禁；没有档位信息的历史
    批次仍按实际结果清单，不猜测它属于哪一级。
    """
    run = store.load_run(batch_id)
    if not run:
        raise ValueError("门禁批次未归档")
    results = tuple(run.get("results") or ())
    if not results:
        raise ValueError("门禁批次没有分项结果")
    inferred = level or _inferred_level(results)
    if required_codes is None:
        codes = (
            {entry.code for entry in default_registry().contract_entries(inferred)}
            if inferred
            else {str(row["metric_id"]) for row in results}
        )
    else:
        codes = {str(code) for code in required_codes}
    if not codes:
        raise ValueError("门禁所需指标清单为空")
    baseline = load_baseline(store, batch_id=baseline_batch, path=baseline_file)
    gate = ci_gate(
        results,
        required_codes=codes,
        gate_targets=target_configs(targets or {}, codes),
        baseline=baseline,
        max_regression=max_regression,
    )
    if inferred:
        gate["trigger_level"] = inferred
    return gate, baseline
