"""T0–T3 触发调度：从注册表 trigger_levels 推导本次该跑的指标集。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Callable

from openkb_eval.core.registry import MetricRegistry
from openkb_eval.engine.runner import RunPlan
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.engine.runner import run_batch
from openkb_eval.engine.policy import validate_execution_policy


def plan_for_level(plan: RunPlan, registry: MetricRegistry, level: str) -> RunPlan:
    """装载方仍须提供所需题库；不因缺题库编造任务，保留所选清单快照。"""
    selected = {e.code for e in registry.select(level)}
    requests = tuple(m for m in plan.metrics if get_definition(m.metric_id).code in selected)
    if not requests:
        raise ValueError('已装载计划不含本级可执行指标')
    return replace(plan, metrics=requests)


class TriggerScheduler:
    """显式tick的周期调度，不在导入模块时启动线程。执行入口由服务/CI调用。"""
    def __init__(self, registry: MetricRegistry, store: Any) -> None:
        self.registry, self.store = registry, store

    def dispatch(self, event_id: str, level: str, execute: Callable[[tuple[str, ...]], Any]) -> Any:
        codes = tuple(e.code for e in self.registry.select(level))
        snapshot = {'registry_version': self.registry.version, 'level': level, 'metrics': codes}
        if not self.store.claim_trigger(event_id, snapshot):
            return None
        try:
            result = execute(codes)
        except Exception:
            self.store.finish_trigger(event_id, 'failed')
            raise
        self.store.finish_trigger(event_id, 'completed')
        return result

    def tick(self, schedule_id: str, first_due: datetime, now: datetime,
             execute: Callable[[tuple[str, ...]], Any], *, interval_days: int = 7) -> Any:
        if first_due.tzinfo is None or now.tzinfo is None or type(interval_days) is not int or interval_days < 1:
            raise ValueError('周期须为正整数天，时间须有时区')
        if now < first_due:
            return None
        slot = (now - first_due) // timedelta(days=interval_days)
        return self.dispatch(f'{schedule_id}:{first_due.isoformat()}:{interval_days}:{slot}', 'T1', execute)


def ci_gate(results: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    """无灯色/不可测不能假冒通过；红灯或执行失败阻断，其余未决为inconclusive。"""
    states = [r.get('status') for r in results]
    blocked = any(s in {'red', 'failed'} for s in states)
    import math
    eligible = all(
        r.get('qualification', {}).get('reportable') is True
        and r.get('coverage', {}).get('complete') is True
        and type(r.get('value')) in {int, float} and math.isfinite(r['value']) and 0 <= r['value'] <= 1
        and not str(r.get('provenance', {}).get('material_origin', '')).startswith('synthetic')
        for r in results
    )
    passed = bool(states) and all(s == 'green' for s in states) and eligible
    return {'status': 'blocked' if blocked else 'passed' if passed else 'inconclusive',
            'exit_code': 0 if passed else 1,
            'reason': None if passed else '有红灯或执行失败' if blocked else '存在观测/不可测项，或缺完整覆盖及正式统计资格'}


def run_registered_batch(plan: RunPlan, client: Any, *, registry: MetricRegistry,
                         store: Any, level: str, event_id: str,
                         check_isolation: Callable[[RunPlan], None], **options: Any) -> Any:
    """按登记级别执行已装载的评测范围，保存全级清单及实际计划，不静默混淆两者。"""
    selected = registry.select(level)
    scoped = plan_for_level(plan, registry, level)
    validate_execution_policy(scoped, level, options, registry)
    actual = [get_definition(m.metric_id).code for m in scoped.metrics]
    snapshot = {'registry_version': registry.version, 'level': level,
                'registered_metrics': [entry.code for entry in selected],
                'actual_metrics': actual,
                'outside_loaded_scope': [entry.code for entry in selected if entry.code not in actual],
                'task_id': plan.scope.task_id,
                'registry': [entry.__dict__ for entry in registry.entries]}
    if not store.claim_trigger(event_id, snapshot):
        return None
    try:
        result = run_batch(scoped, client, check_isolation=check_isolation,
                           result_store=store, registry_version=registry.version,
                           trigger_level=level, execution_registry=registry, **options)
    except Exception:
        store.finish_trigger(event_id, 'failed')
        raise
    store.finish_trigger(event_id, 'completed' if result.status == 'completed' else 'failed')
    return result
