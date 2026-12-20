"""工具层：ToolSpec 定义 + Mock 实现。真实 Probe / Metric 适配器在后续阶段接入。"""

from __future__ import annotations

from openkb_eval.evolve.tools.base import MockToolBase, ProbeErrorCode, ToolOutput
from openkb_eval.evolve.tools.mock_tools import (
    AUDIT_SPEC,
    INJECT_SPEC,
    METRIC_RUN_SPEC,
    RETRIEVE_SPEC,
    FaultyProbeAuditTool,
    MockAuditTool,
    MockMetricRunTool,
    MockRetrieveTool,
    build_mock_registry,
)

__all__ = [
    "AUDIT_SPEC",
    "INJECT_SPEC",
    "METRIC_RUN_SPEC",
    "RETRIEVE_SPEC",
    "FaultyProbeAuditTool",
    "MockAuditTool",
    "MockMetricRunTool",
    "MockRetrieveTool",
    "MockToolBase",
    "ProbeErrorCode",
    "ToolOutput",
    "build_mock_registry",
]
