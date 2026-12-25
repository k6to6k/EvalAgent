"""将 B 侧真实 HTTP 工具和 Dataset 快照装入同一次联调。"""

from __future__ import annotations

from collections.abc import Callable

from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.registry import ToolRegistry
from openkb_eval.evolve.dataset_catalog import DatasetCatalogSnapshot
from openkb_eval.evolve.tools.dataset_catalog import DatasetCatalogTool
from openkb_eval.evolve.tools.metric_http import HttpDiagnosticMetricRunTool
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import ReadOnlyProbeObservation


def build_http_tools(
    probe: HttpxReadOnlyProbeTransport,
    dataset: DatasetCatalogTool,
    metric: HttpDiagnosticMetricRunTool,
    *,
    evidence_writer: Callable[[ReadOnlyProbeObservation], str],
) -> tuple[ToolRegistry, DatasetCatalogSnapshot]:
    """预读 Probe 能力与同轨 Dataset #40，返回 A-3 运行入口的注入依赖。

    HTTP 客户端的生命周期由调用方负责。服务错误直接上报给装配方。
    """
    if probe.is_mock or dataset.is_mock or metric.is_mock:
        raise ConfigError("真实联调要求全部使用实模式工具", error_code="REAL_TOOLS_REQUIRED")
    if not callable(evidence_writer):
        raise ConfigError("真实 Probe 需要受控证据写入器", error_code="PROBE_EVIDENCE_WRITER_REQUIRED")

    registry = ToolRegistry()
    for name in sorted(probe.supported_probes()):
        registry.register(probe.bind_tool(f"probe.{name}", evidence_writer=evidence_writer))
    registry.register(dataset)
    registry.register(metric)

    catalog = dataset.invoke({"track": metric.track})
    return registry, DatasetCatalogSnapshot.model_validate(catalog.payload)
