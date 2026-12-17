"""转换 A、B 与指标服务之间使用的注册表和只读能力声明。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

_METRIC_AUDIT_SCOPES = frozenset({
    "corpus_stats", "embedding_version", "extraction", "capability", "acl_model", "changelog",
})


def to_agent_metric_registry(
    version: str, entries: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """将指标组 MetricRegistration 的 JSON 输出转换为 A 侧注册表文件内容。"""
    if not isinstance(version, str) or not version.strip():
        raise ValueError("指标组注册表必须附带版本")
    metrics = []
    seen: set[str] = set()
    for entry in entries:
        code = entry.get("code")
        levels = entry.get("trigger_levels")
        evaluator_llm = entry.get("evaluator_llm")
        if not isinstance(code, str) or not code.strip() or code in seen:
            raise ValueError("指标编码缺失或重复")
        if not isinstance(levels, (list, tuple)) or not levels or any(
            level not in ("T0", "T1", "T2", "T3") for level in levels
        ):
            raise ValueError(f"指标 {code} 的触发级别无效")
        if len(levels) != len(set(levels)):
            raise ValueError(f"指标 {code} 的触发级别重复")
        if type(evaluator_llm) is not bool or evaluator_llm and "T0" in levels:
            raise ValueError(f"指标 {code} 的评测侧模型依赖声明无效")
        metrics.append({
            "metric_id": code,
            "trigger_levels": list(levels),
            "backend_type": "llm_judge" if evaluator_llm else "deterministic",
        })
        seen.add(code)
    if not metrics:
        raise ValueError("指标组注册表为空")
    return {"version": version, "metrics": metrics}


def to_metric_probe_capability(data: Mapping[str, Any], *, version: str) -> dict[str, Any]:
    """将已核验的 Probe 能力回包转换为指标执行器的只读能力声明。"""
    probes = [probe for probe in data["probes"] if probe in {"query", "retrieve", "audit"}]
    result: dict[str, Any] = {
        "probes": probes, "modes": list(data["modes"]), "probe_version": version,
    }
    if "params" in data:
        result["params"] = data["params"]
    detail = data.get("audit_scopes_detail")
    if "audit" in probes and isinstance(detail, Mapping):
        scopes = {}
        for scope, entry in detail.items():
            if scope not in _METRIC_AUDIT_SCOPES:
                continue
            if isinstance(entry, Mapping):
                if entry.get("implemented") is not True or entry.get("authorized") is not True:
                    continue
                entry = entry.get("blocks")
            # bhtbk 的授权标志只说明 scope，不足以证明它开放了具体分块。
            if isinstance(entry, list):
                scopes[scope] = list(entry)
        if scopes:
            result["audit_scopes_detail"] = scopes
    rule = data.get("stale_sensitive_rule")
    if isinstance(rule, str) and rule:
        result["stale_sensitive_rule"] = rule
    return result
