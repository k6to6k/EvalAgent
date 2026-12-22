"""HHEM-2.1-Open 本地事实一致性后端（faithfulness 可选实现）。"""

from __future__ import annotations

import hashlib
import math
from importlib.metadata import version
from pathlib import Path
from typing import Any

from openkb_eval.metrics.base import MetricBackend, MetricResult
from openkb_eval.metrics.common import aggregate

from .contracts import PluginHealth


class HhemFaithfulnessBackend:
    plugin_kind = "metric_backend"
    capabilities = ("FACTUAL_CONSISTENCY",)
    metric_codes = ("faithfulness",)
    plugin_id = "hhem"

    def __init__(self, model_dir: str | Path, *, foundation_dir: str | Path | None = None,
                 max_length: int = 4096) -> None:
        import torch
        from transformers import AutoConfig, AutoModelForSequenceClassification

        self.model_dir = Path(model_dir)
        if not self.model_dir.is_dir():
            raise ValueError(f"HHEM 模型目录不存在：{self.model_dir}")
        config_path = self.model_dir / "config.json"
        if not config_path.is_file():
            raise ValueError("HHEM 模型目录缺 config.json")
        config = AutoConfig.from_pretrained(
            str(self.model_dir), trust_remote_code=True, local_files_only=True,
        )
        if foundation_dir:
            config.foundation = str(foundation_dir)
        self.model = AutoModelForSequenceClassification.from_pretrained(
            str(self.model_dir), trust_remote_code=True,
            config=config, local_files_only=True,
        )
        self.model.eval()
        self._torch = torch
        self.max_length = max_length
        self.version = f"hhem-2.1-open/transformers-{version('transformers')}"
        self._config_hash = hashlib.sha256(config_path.read_bytes()).hexdigest()[:16]

    def health(self) -> PluginHealth:
        return PluginHealth(self.model is not None, "HHEM local model ready")

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id, "plugin_kind": self.plugin_kind,
            "plugin_version": self.version, "metric_codes": list(self.metric_codes),
            "capabilities": list(self.capabilities),
            "model_dir": str(self.model_dir), "config_hash": self._config_hash,
            "score_definition": "HHEM probability of factual consistency (0..1)",
        }

    def _score(self, premise: str, hypothesis: str) -> float:
        with self._torch.no_grad():
            raw = self.model.predict([(premise, hypothesis)])
        try:
            value = float(raw[0])
        except (TypeError, ValueError, IndexError) as exc:
            raise ValueError("HHEM 返回结构不是单个分数") from exc
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError("HHEM 分数不在 0..1")
        return value

    def compute(self, code: str, samples: list[Any]) -> MetricResult:
        if code != "faithfulness":
            raise ValueError("HHEM 插件只实现 faithfulness")
        rows: list[dict[str, Any]] = []
        for sample in samples:
            row: dict[str, Any] = {"case_id": sample.case_id, "value": None}
            if not sample.context_verified or sample.context_snapshot is None:
                row["na_reason"] = "忠实度缺少本次实际生成上下文"
            else:
                try:
                    row["value"] = self._score(
                        sample.context_snapshot, sample.response.answer,
                    )
                except Exception as exc:  # noqa: BLE001 - 单题失败按 N/A
                    row["na_reason"] = f"HHEM 输出无效：{type(exc).__name__}"
            rows.append(row)
        result = aggregate("faithfulness", rows)
        result.backend = MetricBackend.llm_judge
        result.detail = dict(result.detail or {})
        result.detail.update(
            backend="hhem", plugin_backend="hhem", plugin_provenance=self.provenance(),
            hhem_score_summary={"valid": sum(r["value"] is not None for r in rows),
                                "total": len(rows)},
        )
        return result


__all__ = ["HhemFaithfulnessBackend"]
