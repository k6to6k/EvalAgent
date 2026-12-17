"""Offline metadata checks for result provenance and trend comparability."""

from __future__ import annotations

import json
from typing import Any

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.numbering_preview import SCHEMES


def _problems(record: dict[str, Any]) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []

    def add(field: str, detail: str, *, missing: bool = False) -> None:
        problems.append(
            {"field": field, "detail": detail, "status": "missing" if missing else "failed"}
        )

    for name in ("run_id", "metric_id", "metric_definition_version", "evidence_reference"):
        value = record.get(name)
        if not isinstance(value, str) or not value.strip():
            add(name, f"{name} 须为非空字符串", missing=name not in record)
    if record.get("numbering_scheme") not in SCHEMES:
        add("numbering_scheme", "须声明已知编号方案", missing="numbering_scheme" not in record)
    datasets = record.get("dataset_versions")
    if not isinstance(datasets, dict) or not datasets:
        add(
            "dataset_versions", "须为非空的数据集版本对象", missing="dataset_versions" not in record
        )
    else:
        for dataset, version in datasets.items():
            if (
                dataset not in lg.DATASETS
                or not isinstance(version, str)
                or lg.VERSION_PATTERN.fullmatch(version) is None
            ):
                add("dataset_versions", f"数据集版本不合规：{dataset}={version!r}")
    probes = record.get("probe_versions")
    if (
        not isinstance(probes, dict)
        or not probes
        or any(
            not isinstance(key, str)
            or not key.strip()
            or not isinstance(value, str)
            or not value.strip()
            for key, value in probes.items()
        )
    ):
        add(
            "probe_versions", "须记录实际探针名称与非空版本", missing="probe_versions" not in record
        )
    sample = record.get("sample_set_sha256")
    if not isinstance(sample, str) or lg.SHA256_PATTERN.fullmatch(sample) is None:
        add("sample_set_sha256", "须为小写 64 位 SHA256", missing="sample_set_sha256" not in record)
    if not isinstance(record.get("evaluation"), dict):
        add("evaluation", "须记录指标计算配置对象", missing="evaluation" not in record)
    else:
        try:
            json.dumps(record["evaluation"], allow_nan=False)
        except (TypeError, ValueError):
            add("evaluation", "须为可序列化的有限 JSON 值")
    judge = record.get("judge")
    if not isinstance(judge, dict) or type(judge.get("used")) is not bool:
        missing = "judge" not in record or (isinstance(judge, dict) and "used" not in judge)
        add("judge.used", "须显式为布尔值", missing=missing)
    elif judge["used"]:
        for field in ("model_version", "prompt_version"):
            value = judge.get(field)
            if not isinstance(value, str) or not value.strip():
                add("judge." + field, "启用裁判时须给出非空版本", missing=field not in judge)
    return problems


def compare_results(payload: dict[str, Any]) -> dict[str, Any]:
    """Check declared metadata without verifying underlying evidence or calculating scores."""
    left = payload.get("baseline")
    right = payload.get("current")
    if not isinstance(left, dict) or not isinstance(right, dict):
        raise ValueError("baseline/current 须为结果元数据对象")
    problems = {
        name: _problems(record) for name, record in (("baseline", left), ("current", right))
    }
    reasons = []
    changes = []
    reset = False
    if any(problems.values()):
        return {
            "status": "failed"
            if any(issue["status"] == "failed" for issues in problems.values() for issue in issues)
            else "missing",
            "direct_comparison_allowed": False,
            "baseline_reset_required": False,
            "problems": problems,
            "scope": "declared_result_metadata",
        }
    for key in ("metric_id", "metric_definition_version", "numbering_scheme"):
        if left[key] != right[key]:
            reasons.append(key + "_changed")
    left_versions, right_versions = left["dataset_versions"], right["dataset_versions"]
    if set(left_versions) != set(right_versions):
        reasons.append("dataset_scope_changed")
    for dataset in sorted(set(left_versions) & set(right_versions)):
        before, after = left_versions[dataset], right_versions[dataset]
        if before != after:
            changes.append(
                {"field": "dataset_versions", "dataset": dataset, "before": before, "after": after}
            )
        if int(before.split(".")[0]) != int(after.split(".")[0]):
            reasons.append("gold_major_changed:" + dataset)
            reset = True
    first_judge, second_judge = left["judge"], right["judge"]
    if first_judge["used"] != second_judge["used"]:
        reasons.append("judge_usage_changed")
    elif first_judge["used"]:
        for field in ("model_version", "prompt_version"):
            if first_judge[field] != second_judge[field]:
                reasons.append("judge_" + field + "_changed")
    if json.dumps(left["evaluation"], sort_keys=True) != json.dumps(
        right["evaluation"], sort_keys=True
    ):
        reasons.append("evaluation_configuration_changed")
    review_reasons = []
    for field in ("probe_versions", "sample_set_sha256"):
        if left[field] != right[field]:
            review_reasons.append(field + "_changed")
    if reset:
        status = "baseline_reset_required"
    elif reasons:
        status = "incomparable"
    elif review_reasons:
        status = "review_required"
    else:
        status = "comparable"
    return {
        "status": status,
        "direct_comparison_allowed": status == "comparable",
        "baseline_reset_required": reset,
        "reasons": reasons,
        "review_reasons": review_reasons,
        "version_changes": changes,
        "baseline_run": left["run_id"],
        "current_run": right["run_id"],
        "evidence_references": [left["evidence_reference"], right["evidence_reference"]],
        "scope": "declared_result_metadata",
    }
