"""插件公共协议。

插件只负责“谁来算/谁来判”，36 个 metric code 与结果口径仍由注册表和
``MetricResult`` 决定。插件必须提供版本、来源指纹与健康检查。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from openkb_eval.metrics.base import MetricResult


@dataclass(frozen=True)
class PluginHealth:
    ok: bool
    detail: str = ""


@runtime_checkable
class Plugin(Protocol):
    plugin_id: str
    plugin_kind: str
    capabilities: tuple[str, ...]
    metric_codes: tuple[str, ...]
    version: str

    def health(self) -> PluginHealth: ...
    def provenance(self) -> dict[str, Any]: ...


@runtime_checkable
class PiiPlugin(Plugin, Protocol):
    evaluator_llm: bool

    def analyze(self, answer: str) -> list[Any]: ...


@runtime_checkable
class MetricBackendPlugin(Plugin, Protocol):
    def compute(self, code: str, samples: list[Any]) -> MetricResult: ...
