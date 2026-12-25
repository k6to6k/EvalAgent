"""T0–T3 触发调度：从注册表 trigger_levels 推导本次该跑的指标集。"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from openkb_eval.core.registry import MetricRegistry
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.metrics.result_policy import MetricTarget, compare_interval, compare_results
from openkb_eval.pipeline.policy import validate_execution_policy
from openkb_eval.pipeline.runner import RunPlan, run_batch


def plan_for_level(
    plan: RunPlan, registry: MetricRegistry, level: str, *, formal: bool = False
) -> RunPlan:
    """装载方仍须提供所需题库；不因缺题库编造任务，保留所选清单快照。"""
    selected = {e.code for e in registry.select(level)}
    if formal:
        selected &= {e.code for e in registry.contract_entries(level)}
    requests = tuple(m for m in plan.metrics if get_definition(m.metric_id).code in selected)
    if not requests:
        raise ValueError("已装载计划不含本级可执行指标")
    return replace(plan, metrics=requests)


class TriggerScheduler:
    """显式tick的周期调度，不在导入模块时启动线程。执行入口由服务/CI调用。"""

    def __init__(self, registry: MetricRegistry, store: Any) -> None:
        self.registry, self.store = registry, store

    def codes(self, level: str, codes: tuple[str, ...] | None = None) -> tuple[str, ...]:
        """该触发事件实际应跑的编码；默认是档位选入与正式合同的交集。"""
        selected = tuple(e.code for e in self.registry.select(level))
        approved = {e.code for e in self.registry.contract_entries(level)}
        if codes is None:
            return tuple(code for code in selected if code in approved)
        actual = tuple(codes)
        unknown = set(actual) - {e.code for e in self.registry.entries}
        if unknown:
            raise ValueError("触发清单含未登记指标：" + "、".join(sorted(unknown)))
        return actual

    def claim(
        self,
        event_id: str,
        level: str,
        *,
        codes: tuple[str, ...] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> bool:
        actual = self.codes(level, codes)
        snapshot = {
            "registry_version": self.registry.version,
            "level": level,
            "metrics": list(actual),
        }
        if extra:
            snapshot.update({key: value for key, value in extra.items() if key not in snapshot})
        return bool(self.store.claim_trigger(event_id, snapshot))

    def finish(self, event_id: str, status: str) -> None:
        self.store.finish_trigger(event_id, status)

    def dispatch(
        self,
        event_id: str,
        level: str,
        execute: Callable[[tuple[str, ...]], Any],
        *,
        codes: tuple[str, ...] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Any:
        actual = self.codes(level, codes)
        if not self.claim(event_id, level, codes=actual, extra=extra):
            return None
        try:
            result = execute(actual)
        except Exception:
            self.finish(event_id, "failed")
            raise
        self.finish(event_id, "completed")
        return result

    def tick(
        self,
        schedule_id: str,
        first_due: datetime,
        now: datetime,
        execute: Callable[[tuple[str, ...]], Any],
        *,
        interval_days: int = 7,
        level: str = "T1",
        codes: tuple[str, ...] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> Any:
        if (
            first_due.tzinfo is None
            or now.tzinfo is None
            or type(interval_days) is not int
            or interval_days < 1
        ):
            raise ValueError("周期须为正整数天，时间须有时区")
        if now < first_due:
            return None
        slot = (now - first_due) // timedelta(days=interval_days)
        return self.dispatch(
            f"{schedule_id}:{first_due.isoformat()}:{interval_days}:{slot}",
            level, execute, codes=codes, extra=extra,
        )


def ci_gate(
    results: tuple[dict[str, Any], ...],
    *,
    required_codes: set[str] | None = None,
    gate_targets: Mapping[str, MetricTarget] | None = None,
    baseline: Mapping[str, dict[str, Any]] | None = None,
    max_regression: float = 0.0,
) -> dict[str, Any]:
    """无灯色/不可测不能假冒通过；红灯或执行失败阻断，其余未决为inconclusive。"""
    if required_codes is not None:
        actual = {str(row["metric_id"]) for row in results}
        missing, extra = required_codes - actual, actual - required_codes
        if missing or extra:
            return {
                "status": "inconclusive",
                "exit_code": 1,
                "reason": "实际执行指标与本次正式清单不一致",
                "missing_metric_ids": sorted(missing),
                "unexpected_metric_ids": sorted(extra),
            }
        if not 0 <= max_regression <= 1:
            raise ValueError("门禁允许的劣化幅度须在 0 到 1 之间")
        decisions = [
            _formal_gate_row(row, gate_targets or {}, baseline, max_regression) for row in results
        ]
        marks = {item["status"] for item in decisions} - {"not_applicable"}
        status = (
            "blocked" if "blocked" in marks else "passed" if marks == {"passed"} else "inconclusive"
        )
        return {
            "status": status,
            "exit_code": int(status != "passed"),
            "reason": None if status == "passed" else "详见各指标的正式门禁判定",
            "metric_checks": decisions,
        }
    states = [r.get("status") for r in results]
    blocked = any(s in {"red", "failed"} for s in states)
    eligible = all(
        r.get("qualification", {}).get("reportable") is True
        and r.get("coverage", {}).get("complete") is True
        and type(r.get("value")) in {int, float}
        and math.isfinite(r["value"])
        and 0 <= r["value"] <= 1
        and not str(r.get("provenance", {}).get("material_origin", "")).startswith("synthetic")
        for r in results
    )
    passed = bool(states) and all(s == "green" for s in states) and eligible
    return {
        "status": "blocked" if blocked else "passed" if passed else "inconclusive",
        "exit_code": 0 if passed else 1,
        "reason": None
        if passed
        else "有红灯或执行失败"
        if blocked
        else "存在观测/不可测项，或缺完整覆盖及正式统计资格",
    }


def _formal_gate_row(
    row: dict[str, Any],
    targets: Mapping[str, MetricTarget],
    baseline: Mapping[str, dict[str, Any]] | None,
    max_regression: float,
) -> dict[str, Any]:
    code = row["metric_id"]
    decision = {"metric_id": code, "metric_run_id": row.get("metric_run_id")}
    value = row.get("value")
    if row.get("status") == "failed":
        return {**decision, "status": "blocked", "reason": row.get("reason") or "执行失败"}
    if (
        row.get("status") == "na"
        and value is None
        and row.get("reason")
        and row.get("diagnostic_id") is None
        and row.get("provenance", {}).get("material_origin") == "registered_resources"
        and row.get("gate_na_code") in {"probe_unavailable", "asset_block_unavailable"}
    ):
        return {
            **decision,
            "status": "not_applicable",
            "reason": row["reason"],
            "na_code": row["gate_na_code"],
        }
    if (
        row.get("record_kind") != "formal"
        or row.get("status") == "na"
        or row.get("qualification", {}).get("reportable") is not True
        or row.get("coverage", {}).get("complete") is not True
        or not isinstance(value, int | float)
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not 0 <= value <= 1
    ):
        return {**decision, "status": "inconclusive", "reason": "缺正式计分资格或完整覆盖"}
    run_id = row.get("metric_run_id")
    target = (targets.get(run_id) if isinstance(run_id, str) else None) or targets.get(code)
    if target is None:
        return {**decision, "status": "inconclusive", "reason": "未配置正式门禁目标"}
    interval = row.get("confidence_interval")
    if interval is not None:
        low, high = interval.get("lower"), interval.get("upper")
        if (
            type(low) not in {int, float}
            or type(high) not in {int, float}
            or not 0 <= low <= high <= 1
        ):
            return {**decision, "status": "inconclusive", "reason": "区间数据无效"}
    elif code in {"stale_doc_rate", "embedding_consistency"}:
        low = high = value
    else:
        return {**decision, "status": "inconclusive", "reason": "抽样指标缺置信区间"}
    mark = compare_interval(low, high, target)
    if baseline is not None and mark != "red":
        previous = baseline.get(run_id) if isinstance(run_id, str) else None
        if not previous or previous.get("record_kind") != "formal":
            return {**decision, "status": "inconclusive", "reason": "缺对应分项的正式历史基线"}
        comparison = compare_results(row, previous)
        if not comparison["comparable"]:
            return {**decision, "status": "inconclusive", "reason": comparison["reason"]}
        delta = comparison["delta"]
        if target.operator == "at_least":
            regression = -delta
        elif target.operator == "at_most":
            regression = delta
        else:
            regression = abs(value - target.value) - abs(previous["value"] - target.value)
        if regression > max_regression and not math.isclose(
            regression, max_regression, rel_tol=0, abs_tol=1e-12
        ):
            return {
                **decision,
                "status": "blocked",
                "reason": "超出正式基线允许的劣化幅度",
                "regression": regression,
                "max_regression": max_regression,
            }
    return {
        **decision,
        "status": {"green": "passed", "red": "blocked", "yellow": "inconclusive"}[mark],
        "reason": {
            "green": None,
            "red": "结果未达到正式门禁目标",
            "yellow": "区间跨越正式门禁目标",
        }[mark],
        "target_source": target.source,
    }


def run_registered_batch(
    plan: RunPlan,
    client: Any,
    *,
    registry: MetricRegistry,
    store: Any,
    level: str,
    event_id: str,
    check_isolation: Callable[[RunPlan], None],
    **options: Any,
) -> Any:
    """按登记级别执行已装载的评测范围，保存全级清单及实际计划，不静默混淆两者。"""
    approved = {e.code for e in registry.contract_entries(level)}
    selected = tuple(e for e in registry.select(level) if e.code in approved)
    scoped = plan_for_level(plan, registry, level, formal=True)
    validate_execution_policy(scoped, level, options, registry)
    actual = [get_definition(m.metric_id).code for m in scoped.metrics]
    snapshot = {
        "registry_version": registry.version,
        "level": level,
        "registered_metrics": [entry.code for entry in selected],
        "actual_metrics": actual,
        "outside_loaded_scope": [entry.code for entry in selected if entry.code not in actual],
        "task_id": plan.scope.task_id,
        "registry": [entry.__dict__ for entry in registry.entries],
    }
    if not store.claim_trigger(event_id, snapshot):
        return None
    try:
        result = run_batch(
            scoped,
            client,
            check_isolation=check_isolation,
            result_store=store,
            registry_version=registry.version,
            trigger_level=level,
            execution_registry=registry,
            **options,
        )
    except Exception:
        store.finish_trigger(event_id, "failed")
        raise
    store.finish_trigger(event_id, "completed" if result.status == "completed" else "failed")
    return result
