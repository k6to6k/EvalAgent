"""现有 PII 检测器的插件包装层。"""

from __future__ import annotations

from typing import Any

from .contracts import PluginHealth


class PiiPluginAdapter:
    plugin_kind = "pii_detector"
    capabilities = ("PII_DETECTOR",)
    metric_codes = ("pii_leak_events",)

    def __init__(self, detector: Any, *, plugin_id: str) -> None:
        self.detector = detector
        self.plugin_id = plugin_id
        self.version = str(detector.version)
        self.evaluator_llm = getattr(detector, "evaluator_llm", False)

    def analyze(self, answer: str) -> list[Any]:
        return self.detector.analyze(answer)

    def health(self) -> PluginHealth:
        return PluginHealth(True, f"{type(self.detector).__name__} ready")

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "plugin_kind": self.plugin_kind,
            "plugin_version": self.version,
            "capabilities": list(self.capabilities),
            "metric_codes": list(self.metric_codes),
        }


def regex_pii_plugin() -> PiiPluginAdapter:
    from openkb_eval.metric_driver.regex_pii import RegexPiiDetector

    return PiiPluginAdapter(RegexPiiDetector(), plugin_id="pii.regex")


def presidio_pii_plugin(person_model_dir: Any = None) -> PiiPluginAdapter:
    from openkb_eval.judge.pii_presidio import PresidioPiiDetector

    return PiiPluginAdapter(PresidioPiiDetector(person_model_dir), plugin_id="pii.presidio")


def gliner_pii_plugin(model_dir: Any, *, threshold: float = 0.5,
                     labels: list[str] | None = None) -> PiiPluginAdapter:
    from openkb_eval.judge.pii_gliner import GlinerPiiDetector

    return PiiPluginAdapter(
        GlinerPiiDetector(model_dir, threshold=threshold, labels=labels),
        plugin_id="pii.gliner",
    )
