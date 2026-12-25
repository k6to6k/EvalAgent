"""现有 LLM 裁判的内置插件描述（保持原 callback 实现不变）。"""

from __future__ import annotations

import os
from typing import Any

from .contracts import PluginHealth


class CompanyLlmJudgePlugin:
    plugin_id = "judge.company_llm"
    plugin_kind = "judge_callbacks"
    capabilities = ("SEMANTIC_JUDGE",)
    metric_codes = (
        "answer_correctness", "answer_relevancy", "faithfulness",
        "citation_coverage", "extraction_hallucination",
    )

    def __init__(self) -> None:
        self.version = str(os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash"))

    def health(self) -> PluginHealth:
        return PluginHealth(True, "现有 company LLM 裁判回调")

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id, "plugin_kind": self.plugin_kind,
            "plugin_version": self.version, "metric_codes": list(self.metric_codes),
            "capabilities": list(self.capabilities),
            "model": self.version,
            "integration": "judge_answer / judge_sample / judge_extraction callbacks",
        }


__all__ = ["CompanyLlmJudgePlugin"]
