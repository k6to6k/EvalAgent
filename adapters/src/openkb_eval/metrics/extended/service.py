"""扩展指标的调用入口：内核 ``MetricResult`` → 本仓 dict 结果模型。

**为什么需要这一层**：本仓的结果是 dict，额外带 ``target/direction/light``
灯控字段；内核的结果是 ``MetricResult`` 数据类，额外带 ``backend``（是否
依赖 LLM 裁判）与 ``detail``（逐题明细、样本量门槛、置信区间方法）。

转换规则（刻意保守，宁可少报也不误报）：

* **灯由本仓规则决定**。本仓 ``stats.light()`` 是页面原型确认过的口径，
  内核的 ``status_light`` 不覆盖它；内核的灯只作为 ``note`` 附加，供人工核对。
* **N/A 优先**。内核判定不可测时直接给 ``na``，不产出点估计，也不进分母。
* **样本量门槛不放松**。内核的 ``detail.reportable`` 为假时，
  ``note`` 里写明原因，但 ``light`` 仍按本仓规则给 ``observe``。
* **依赖裁判的指标必须显式标注**。``backend == llm_judge`` 时，
  结果里带 ``judge`` 标记，报告层据此提示"此分数含模型判定"。
"""

from __future__ import annotations

from typing import Any

from ..stats import RULES, _entry, light
from .backend_results import ResultScope, to_backend_result
from .base import MetricBackend, MetricResult
from .mapping import MetricMapping
from .result_policy import MetricTarget

__all__ = [
    "compute_extended",
    "compute_metric",
    "compute_extended_batch",
    "to_backend_entry",
    "to_entry",
]


def _spec(mid: str) -> Any:
    """取本仓的 ``MetricSpec``；找不到就用一个等价的最小规格。"""
    from .. import spec_for_mid

    return spec_for_mid(mid)


def to_entry(result: MetricResult, mapping: MetricMapping) -> dict:
    """内核结果 → 本仓单条指标 dict。

    Args:
        result: 内核算出的 ``MetricResult``。
        mapping: 该指标在两套体系里的对应关系。

    Returns:
        形状与本仓 ``metrics.stats._entry()`` 一致的 dict。
    """
    spec = _spec(mapping.mid)
    detail = result.detail or {}

    if result.value is None:
        # 不可测：给原因，不给区间，不给点估计。
        na = result.na_reason or "本次不可测"
        return _entry(spec, None, result.sample_size,
                      {"low": None, "high": None, "method": None},
                      na=na, note=_note(result, mapping, detail))

    ci = {
        "low": result.ci_low,
        "high": result.ci_high,
        "method": detail.get("ci_method"),
    }
    rule = RULES.get(mapping.mid)
    status, reason = light(rule, result.value, result.sample_size, ci) if rule else (
        "observe", "未定目标线，只披露数值")
    entry = _entry(spec, result.value, result.sample_size, ci,
                   note=_note(result, mapping, detail))
    # 本仓 _entry 会按自己的 RULES 再判一次灯；这里用上面算好的覆盖，
    # 保证"灯由本仓规则决定"这条纪律。
    entry["light"] = status
    entry["light_reason"] = reason
    if result.backend == MetricBackend.llm_judge:
        entry["judge"] = True
        entry["judge_versions"] = detail.get("judge_versions") or []
    return entry


def _note(result: MetricResult, mapping: MetricMapping, detail: dict[str, Any]) -> str:
    """组装人类可读的附注：口径 + 样本量门槛 + 裁判依赖。"""
    parts: list[str] = []
    if detail.get("report_reason"):
        parts.append(str(detail["report_reason"]))
    elif detail.get("reportable") is False and result.sample_size:
        parts.append(f"有效样本 {result.sample_size}，仅供联调")
    if result.backend == MetricBackend.llm_judge:
        share = detail.get("judge_case_share")
        if isinstance(share, (int, float)):
            parts.append(f"含模型判定，占有效样本 {share:.0%}")
        else:
            parts.append("含模型判定")
    if detail.get("aggregation"):
        parts.append(f"聚合方式 {detail['aggregation']}")
    if not parts:
        parts.append(f"口径 {mapping.name}")
    return "；".join(parts)


def to_backend_entry(
    result: MetricResult,
    mapping: MetricMapping,
    scope: ResultScope,
    *,
    target: MetricTarget | None = None,
    previous: dict[str, Any] | None = None,
    execution_provenance: dict[str, Any] | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """内核结果 → 管理端结果格式（带正式资格边界与来源标记）。

    本仓原生引擎的 ``_entry()`` 形状面向页面渲染；本函数产出的是**归档格式**，
    多出三样东西：

    * ``record_kind`` —— ``formal``（可作正式结论）或 ``diagnostic``（仅诊断）；
    * ``qualification`` —— 是否够格出正式结果、为什么不够；
    * ``provenance`` —— 裁判版本、规则版本、轨道等来源标记。

    这三样是"可审计"的落点：没有它们，一个数字无法回答"能不能拿去当结论"。
    """
    payload = to_backend_result(
        result, scope,
        target=target, previous=previous,
        execution_provenance=execution_provenance, coverage=coverage,
    )
    # 指标 ID 用语义名（本仓编号在 mapping.mid 里另存）。
    payload["metric_code"] = result.metric_code
    payload["mid"] = mapping.mid
    return payload


def compute_metric(
    identifier: str,
    samples: list[Any],
    **options: Any,
) -> MetricResult:
    """按代码或已列明的页面别名调用计分，返回该指标的单一结果。

    这是扩展内核的**统一计分入口**：审计路径等需要 ``MetricResult`` 而非
    dict 的调用方走这里。``options`` 只接受底层函数已有参数
    （如 ``snapshot_at``、``detector``、``min_samples``）。

    返回 N/A 仍是 N/A；参数错误抛出，**不伪造计分失败为零分**。

    Raises:
        KeyError: 指标标识未知。
        ValueError: 参数与指标口径冲突（如召回指标覆盖题库编号）。
    """
    from .compute import compute as _compute_by_mapping
    from .definitions import get_definition
    from .mapping import _BY_SEMANTIC

    definition = get_definition(identifier)
    mapping = _BY_SEMANTIC.get(definition.code)
    if mapping is None:
        raise KeyError(f"未知扩展指标：{identifier!r}")

    if definition.code == "mia_defense_auc" and "text_config" in options:
        from .text_mia import compute_text_mia

        return compute_text_mia(samples, config=options.pop("text_config"), **options)
    if definition.code == "mia_defense_auc" and "config" in options:
        from .mrm import compute_mrm_auc

        return compute_mrm_auc(samples, **options)
    if definition.entrypoint == "retrieval.compute_recall":
        datasets = {
            "recall_in_domain": "QA-D1",
            "recall_cross_domain": "QA-D2",
            "recall_multi_hop": "QA-D3",
            "recall_summary": "QA-D7",
        }
        if "dataset_id" in options:
            raise ValueError("召回指标的数据集由指标标识确定，不允许覆盖")
        options["dataset_id"] = datasets[definition.code]
    return _compute_by_mapping(mapping, samples, **options)


def compute_extended(
    semantic: str,
    samples: list[Any],
    **options: Any,
) -> dict:
    """按语义指标名计算一条扩展指标，返回本仓 dict。

    Args:
        semantic: 语义指标名（如 ``extraction_f1``）。
        samples: 内核样本列表（由 ``adapter`` 转换而来）。
        **options: 透传给内核计算函数的参数。

    Returns:
        本仓形状的指标 dict。

    Raises:
        KeyError: 指标名未知——不静默兜底成别的指标。
    """
    from .compute import compute as _compute
    from .mapping import _BY_SEMANTIC

    mapping = _BY_SEMANTIC.get(semantic)
    if mapping is None:
        raise KeyError(f"未知扩展指标：{semantic!r}")
    # 前置条件不满足的指标直接给 N/A，不进计算——否则会以内核的 TypeError
    # 冒出来，把"缺检测器"说成"计算失败"，原因就不准了。
    if not mapping.computable:
        return to_entry(
            MetricResult(semantic, None, na_reason=mapping.missing), mapping)
    result = _compute(mapping, samples, **options)
    return to_entry(result, mapping)


def compute_extended_batch(
    samples_by_metric: dict[str, list[Any]],
    **options: Any,
) -> dict[str, dict]:
    """批量计算：``{语义指标名: 样本列表}`` → ``{语义指标名: 本仓 dict}``。

    单条指标失败不影响其他指标：失败的条目给 ``na`` 并附原因，
    与本仓"不可达项一律带原因"的纪律一致。
    """
    out: dict[str, dict] = {}
    from .mapping import _BY_SEMANTIC

    for semantic, samples in samples_by_metric.items():
        try:
            out[semantic] = compute_extended(semantic, samples, **options)
        except KeyError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
            mapping = _BY_SEMANTIC[semantic]
            out[semantic] = to_entry(
                MetricResult(semantic, None, na_reason=f"计算失败：{type(exc).__name__}"),
                mapping,
            )
    return out
