"""计分结果转换为管理端字段，并应用显式目标和比较策略。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from openkb_eval.metrics.base import MetricResult
from openkb_eval.metrics.catalog import get_definition
from openkb_eval.metrics.result_policy import (
    MIN_SAMPLE_FOR_LIGHTS,
    MetricTarget,
    compare_results,
    decide_presentation,
)


@dataclass(frozen=True)
class ResultScope:
    task_id: str
    adapter_id: str
    tested_system: str
    track: str | None = None
    question_source: str | None = None


def result_record_kind(result: dict[str, Any]) -> str:
    """返回值与持久档案共用同一正式资格边界。

    Args: result
    Returns: str。
    Raises: 无额外业务异常。
    Example: result_record_kind(result)
    """
    return (
        "formal"
        if (
            result.get("qualification", {}).get("reportable") is True
            and result.get("status") not in {"na", "failed"}
            and result.get("coverage", {}).get("complete") is True
            and not str(result.get("provenance", {}).get("material_origin", "")).startswith(
                "synthetic"
            )
        )
        else "diagnostic"
    )


def to_backend_result(
    result: MetricResult,
    scope: ResultScope,
    *,
    target: MetricTarget | None = None,
    previous: dict[str, Any] | None = None,
    execution_provenance: dict[str, Any] | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """使用显式目标和区间判灯；正式持久写入由结果服务负责。

    不透传 detail/cases，避免把内部材料和诊断原文带到管理端。
    不存在的总数、区间方法和排除数保持 null，不补造。

    Args: result, scope, target, previous, execution_provenance, coverage
    Returns: dict[str, Any]。
    Raises: 输入不满足约束时可能抛出 ValueError。
    Example: to_backend_result(result, scope, target=target, previous=previous, execution_provenance=execution_provenance, coverage=coverage)
    """
    if not scope.task_id or not scope.adapter_id or not scope.tested_system:
        raise ValueError("结果必须关联真实任务、适配器及执行时的被测系统属性")
    if scope.track not in {None, "PUBLIC", "PRIVATE"}:
        raise ValueError("轨道无效")
    definition = get_definition(result.metric_code)
    if result.value is not None and (not math.isfinite(result.value) or not 0 <= result.value <= 1):
        raise ValueError("当前目录指标值必须在0到1之间")
    if type(result.sample_size) is not int or result.sample_size < 0:
        raise ValueError("有效样本量无效")
    detail = result.detail or {}
    # 过期率有效分母是时效敏感文档；扫描总量另列，不能与它混用。
    total = detail.get(
        "total_count", detail.get("sensitive_count", detail.get("total_collections"))
    )
    excluded = detail.get("excluded_count")
    for count in (total, excluded):
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("样本统计无效")
    if total is not None and excluded is not None and total != result.sample_size + excluded:
        raise ValueError("样本总数、有效数和排除数不一致")
    ci = None
    if (result.ci_low is None) != (result.ci_high is None):
        raise ValueError("区间必须成对提供")
    if result.ci_low is not None and result.ci_high is not None:
        if result.value is None or not 0 <= result.ci_low <= result.ci_high <= 1:
            raise ValueError("区间无效或不可测结果携带区间")
        ci = {
            "level": 0.95,
            "lower": result.ci_low,
            "upper": result.ci_high,
            "method": detail.get("ci_method"),
        }
    reason = result.na_reason if result.value is None else detail.get("report_reason")
    if result.value is None and not result.na_reason:
        raise ValueError("不可测结果必须说明原因")
    decision = decide_presentation(result, target)
    payload = {
        "metric_id": definition.code,
        "name": definition.name,
        "task_id": scope.task_id,
        "adapter_id": scope.adapter_id,
        "tested_system": scope.tested_system,
        "track": scope.track,
        "question_source": scope.question_source,
        "value": result.value,
        "unit": definition.unit,
        "status": decision["status"],
        "reason": reason or decision["reason"],
        "confidence_interval": ci,
        "sample": {
            "valid_count": result.sample_size,
            "total_count": total,
            "excluded_count": excluded,
            "scanned_count": detail.get("scanned_count", detail.get("total_collections")),
        },
        "presentation": {
            "minimum_samples_for_lights": MIN_SAMPLE_FOR_LIGHTS,
            "eligible_by_sample_size": result.sample_size >= MIN_SAMPLE_FOR_LIGHTS,
            "trend_only": result.metric_code == "mia_defense_auc",
            "policy_version": decision["policy_version"],
            "confidence_note": (
                "本指标按样本规则只提供点估计，未计算置信区间"
                if result.value is not None and ci is None
                else None
            ),
        },
        "qualification": {
            "reportable": detail.get("reportable") is True and result.value is not None,
            "reason": detail.get("report_reason") or result.na_reason,
        },
        "provenance": {
            key: detail[key]
            for key in (
                "refusal_rule_version",
                "judge_versions",
                "rule_versions",
                "judge_case_share",
                "judge_participation",
                "judge_entity_share",
                "comparable_to_deterministic",
                "audit_snapshot_proof",
                "feedback_source",
                "prompt_versions",
                "detector_version",
                "safety_configuration",
            )
            if key in detail
        },
        "comparison": None,
        "target": decision["target"],
        "related": [],
        "diagnostics": {
            key: detail[key]
            for key in (
                "snapshot_at",
                "snapshot_complete",
                "stale_count",
                "date_coverage",
                "sensitive_date_coverage",
                "feedback_fill_rate",
                "active_channels",
                "insufficient_feedback",
                "manual_review_pending",
                "role_failure_count",
                "safety_failure_count",
                "both_failure_count",
                "attack_type_breakdown",
                "research_only",
                "protocol_version",
                "config_fingerprint",
                "calibration_ref",
                "selection_version",
                "response_judge_version",
                "score_semantics",
                "normal_approximation",
                "masks_per_candidate",
                "censoring_policy",
                "censoring_warning",
                "direction_warning",
                "empty_retrieval_count",
                "query_policy",
                "id_used_for_scoring",
                "raw_retrieval_score_used",
                "ngram_size",
                "execution_config",
                "prompt_versions",
                "execution_error_count",
                "candidate_materials_fingerprint",
                "judge_attempted_cases",
                "judge_elapsed_ms",
                "replay_rule_versions",
            )
            if key in detail
        },
    }
    if result.metric_code == "mia_defense_auc":
        valid = [row for row in detail.get("cases", []) if row.get("value") is not None]
        judged = sum(bool(row.get("judge_version") and row.get("prompt_version")) for row in valid)
        share = judged / len(valid) if valid else None
        payload["provenance"].update(
            judge_participation=judged > 0,
            judge_case_share=share,
            comparable_to_deterministic=share is not None and share <= 0.5,
        )

    if result.metric_code == "embedding_consistency" and "drift_collections" in detail:
        payload["diagnostics"].update(
            drift_detected=bool(detail["drift_collections"]),
            drift_collection_count=len(detail["drift_collections"]),
        )

    stamps = payload["provenance"].get("judge_versions") or []
    if stamps and all(isinstance(v, list | tuple) and len(v) == 3 and v[2] for v in stamps):
        payload["provenance"].setdefault("prompt_versions", sorted({v[2] for v in stamps}))
    if execution_provenance:
        payload["provenance"].update(execution_provenance)
    origin = payload["provenance"].get("material_origin")
    if isinstance(origin, str) and origin.startswith("synthetic"):
        payload["qualification"].update(
            reportable=False, reason="合成材料仅供联调，不写正式指标结果"
        )
        if result.value is not None:
            payload["status"] = "observation"
            payload["reason"] = "合成材料仅供联调，不作为正式达标依据"
    if coverage is not None:
        payload["coverage"] = coverage
    if previous is not None:
        payload["comparison"] = compare_results(payload, previous)
    payload["record_kind"] = result_record_kind(payload)
    return payload
