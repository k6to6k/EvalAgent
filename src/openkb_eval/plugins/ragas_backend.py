"""RAGAS 0.4 外部指标后端。

RAGAS 只作为现有 metric code 的可选实现；返回的 ``MetricResult`` 仍使用
OpenKB-Eval 的 code、样本门槛与状态口径。不新增 metric code。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from importlib.metadata import version
from typing import Any

from openkb_eval.metrics.base import MetricBackend, MetricResult
from openkb_eval.metrics.common import aggregate

from .contracts import PluginHealth


class RagasMetricBackend:
    plugin_kind = "metric_backend"
    capabilities = ("SEMANTIC_JUDGE",)
    plugin_id = "ragas"

    def __init__(
        self, *, metrics: tuple[str, ...] = ("answer_relevancy", "faithfulness"),
        model: str = "deepseek-v4.1-flash",
        base_url: str = "http://127.0.0.1:8090/v1", api_key: str = "local-loopback",
        embedding_model: str = "text-embedding-3-small", timeout_s: float = 120.0,
    ) -> None:
        if not metrics:
            raise ValueError("RAGAS 至少需要一个 metric code")
        self.version = version("ragas")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.embedding_model = embedding_model
        self.timeout_s = timeout_s
        self.metric_codes = tuple(metrics)
        from openai import AsyncOpenAI, OpenAI
        from ragas.embeddings import OpenAIEmbeddings
        from ragas.llms import llm_factory
        from ragas.metrics.collections import (
            AnswerCorrectness,
            AnswerRelevancy,
            Faithfulness,
        )

        llm_client = OpenAI(api_key=api_key, base_url=self.base_url, timeout=timeout_s)
        embed_client = AsyncOpenAI(api_key=api_key, base_url=self.base_url, timeout=timeout_s)
        llm = llm_factory(model, client=llm_client)
        embeddings = OpenAIEmbeddings(client=embed_client, model=embedding_model)
        available: dict[str, Any] = {
            "faithfulness": Faithfulness(llm=llm),
            "answer_relevancy": AnswerRelevancy(llm=llm, embeddings=embeddings),
            "answer_correctness": AnswerCorrectness(llm=llm, embeddings=embeddings),
        }
        unknown = set(metrics) - set(available)
        if unknown:
            raise ValueError(f"RAGAS 不支持这些 metric code：{sorted(unknown)}")
        self._metrics = {code: available[code] for code in metrics}
        fingerprint_input = json.dumps(
            {"metrics": list(metrics), "model": model, "base_url": self.base_url,
             "embedding_model": embedding_model},
            ensure_ascii=False, sort_keys=True,
        )
        self._config_hash = hashlib.sha256(fingerprint_input.encode("utf-8")).hexdigest()[:16]

    def health(self) -> PluginHealth:
        return PluginHealth(bool(self._metrics), "RAGAS collections metrics ready")

    def provenance(self) -> dict[str, Any]:
        return {
            "plugin_id": self.plugin_id, "plugin_kind": self.plugin_kind,
            "plugin_version": self.version, "metric_codes": list(self.metric_codes),
            "capabilities": list(self.capabilities),
            "model": self.model, "embedding_model": self.embedding_model,
            "config_hash": self._config_hash,
        }

    async def _ascore_one(self, code: str, sample: Any) -> float:
        metric = self._metrics[code]
        if code == "faithfulness":
            if not sample.context_verified or sample.context_snapshot is None:
                raise ValueError("忠实度缺少本次实际生成上下文")
            result = await metric.ascore(
                user_input=sample.question, response=sample.response.answer,
                retrieved_contexts=[sample.context_snapshot],
            )
        elif code == "answer_relevancy":
            result = await metric.ascore(
                user_input=sample.question, response=sample.response.answer,
            )
        elif code == "answer_correctness":
            if not sample.gold_answer or not sample.gold_answer.strip():
                raise ValueError("答案正确性缺少标准答案")
            result = await metric.ascore(
                user_input=sample.question, response=sample.response.answer,
                reference=sample.gold_answer,
            )
        else:
            raise ValueError(f"RAGAS 不支持该 metric code：{code}")
        value = getattr(result, "value", result)
        if type(value) not in (int, float) or not math.isfinite(float(value)):
            raise ValueError("RAGAS 返回了非有限分数")
        value = float(value)
        if not 0.0 <= value <= 1.0:
            raise ValueError("RAGAS 返回分数不在 0..1")
        return value

    async def _gather(self, code: str, samples: list[Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for sample in samples:
            row: dict[str, Any] = {"case_id": sample.case_id, "value": None}
            try:
                row["value"] = await self._ascore_one(code, sample)
            except Exception as exc:  # noqa: BLE001 - 单题失败按 N/A，不造分
                row["na_reason"] = f"RAGAS 输出无效：{type(exc).__name__}"
            rows.append(row)
        return rows

    def compute(self, code: str, samples: list[Any]) -> MetricResult:
        if code not in self._metrics:
            raise ValueError(f"RAGAS 插件未启用 metric code：{code}")
        rows = asyncio.run(self._gather(code, samples))
        result = aggregate(code, rows)
        result.backend = MetricBackend.llm_judge
        result.detail = dict(result.detail or {})
        result.detail.update(
            backend="ragas", plugin_backend="ragas", plugin_provenance=self.provenance(),
            ragas_score_summary={"valid": sum(r["value"] is not None for r in rows),
                                 "total": len(rows)},
        )
        return result


__all__ = ["RagasMetricBackend"]
