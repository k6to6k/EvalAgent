"""API、注册表入口和直接SDK共用的执行级别约束。"""
from typing import Any

from ...core.trigger_registry import LEVELS, MetricRegistry, default_registry
from ...metrics.extended.definitions import get_definition

JUDGE_CALLBACKS = ('judge_answer', 'judge_attack', 'judge_sample', 'judge_extraction', 'judge_mia')


def validate_execution_policy(plan: Any, level: str | None, options: dict[str, Any],
                              registry: MetricRegistry | None = None) -> None:
    if level is None:
        return  # 保留原离线SDK入口；显式声明级别时严格执行
    if level not in LEVELS:
        raise ValueError('未知触发级别')
    registry = registry or default_registry()
    allowed = {e.code for e in registry.select(level)}
    if any(get_definition(m.metric_id).code not in allowed for m in plan.metrics):
        raise ValueError('执行计划包含不属于本级的指标，不允许绕过注册表')
    if level == 'T0':
        if any(options.get(name) is not None for name in JUDGE_CALLBACKS):
            raise ValueError('T0禁止配置生成式裁判回调')
        detector = options.get('pii_detector')
        if detector is not None and getattr(detector, 'evaluator_llm', None) is not False:
            raise ValueError('T0检测器必须声明evaluator_llm=False')
