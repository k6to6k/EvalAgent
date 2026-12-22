"""插件加载失败时的显式降级对象：整批不崩、受影响指标 N/A，不静默回退。"""

from __future__ import annotations

from typing import Any

from openkb_eval.metrics.base import MetricBackend, MetricResult

from .contracts import PluginHealth


class UnavailableMetricBackend:
    plugin_kind = "metric_backend"

    def __init__(self, plugin_id: str, metric_codes: tuple[str, ...], reason: str) -> None:
        self.plugin_id = plugin_id
        self.metric_codes = tuple(metric_codes)
        self.capabilities = ("SEMANTIC_JUDGE",)
        self.version = "unavailable"
        self.reason = reason

    def health(self) -> PluginHealth:
        return PluginHealth(False, self.reason)

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id, "plugin_kind": self.plugin_kind,
            "plugin_version": self.version, "metric_codes": list(self.metric_codes),
            "capabilities": list(self.capabilities),
            "load_error": self.reason, "available": False,
        }

    def compute(self, code: str, samples: list[Any]) -> MetricResult:
        return MetricResult(
            code, None, na_reason=f"插件加载失败（{self.plugin_id}）：{self.reason}",
            backend=MetricBackend.llm_judge,
            detail={
                "plugin_backend": self.plugin_id,
                "plugin_provenance": self.provenance(),
                "plugin_load_failed": True,
                "reportable": False,
            },
        )


class UnavailablePiiPlugin:
    plugin_kind = "pii_detector"
    capabilities = ("PII_DETECTOR",)
    metric_codes = ("pii_leak_events",)
    evaluator_llm = False

    def __init__(self, plugin_id: str, reason: str) -> None:
        self.plugin_id = plugin_id
        self.version = "unavailable"
        self.reason = reason
        self.unavailable_reason = reason

    def analyze(self, answer: str) -> list[Any]:
        raise RuntimeError(f"PII 插件加载失败：{self.reason}")

    def health(self) -> PluginHealth:
        return PluginHealth(False, self.reason)

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id, "plugin_kind": self.plugin_kind,
            "plugin_version": self.version, "metric_codes": list(self.metric_codes),
            "capabilities": list(self.capabilities),
            "load_error": self.reason, "available": False,
        }


__all__ = ["UnavailableMetricBackend", "UnavailablePiiPlugin"]
