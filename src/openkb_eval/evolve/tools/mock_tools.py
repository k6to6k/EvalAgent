"""Mock 工具集：不访问任何真实系统。

工具清单与 v3.0 §8.2 对齐：

    probe.audit      §8.2.2 POST /probe/v1/audit（只读，按 scope 取证）
    probe.retrieve   §8.2.2 POST /probe/v1/retrieve（只读，返回 chunks）
    metric.run       §8.2.3 逻辑工具名（Metric 负责计算与写入，Agent 不写分数）

刻意**不提供**：
    probe.inject / probe.rollback —— 需授权与安全凭证，本期不开放（R-8 / D-02）
    metric.write                  —— 不存在该能力（§8.2.3 明确「没有供 Agent
                                     直接写正式数值的接口」）

同时提供一个 ``FaultyProbeAuditTool`` 用于演示「工具失败必须保留错误、不得伪造成功」。
真实适配器接入时实现同样的 ``invoke`` 即可替换，校验和执行链路不变。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from openkb_eval.agent_core.models import EvidenceSource, ToolLayer, ToolSideEffect, ToolSpec
from openkb_eval.agent_core.registry import Tool, ToolRegistry
from openkb_eval.evolve.tools.base import MockToolBase, ProbeErrorCode, ToolOutput, UnimplementedTool

# ---------------------------------------------------------------------------
# ToolSpec 定义（§8.2.1：注册信息必须显式登记参数、副作用、超时与错误语义）
# ---------------------------------------------------------------------------

AUDIT_SPEC = ToolSpec(
    name="probe.audit",
    layer=ToolLayer.PROBE,
    params_schema={
        "type": "object",
        "required": ["scopes"],
        "additionalProperties": False,
        "properties": {
            "scopes": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": ["changelog", "corpus_stats", "embedding_version", "acl_model"],
                },
            },
            "since": {"type": "string"},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=True,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=30_000,
    error_semantics=["1001", "1002", "1004", "2001", "3001", "3002"],
)

RETRIEVE_SPEC = ToolSpec(
    name="probe.retrieve",
    layer=ToolLayer.PROBE,
    params_schema={
        "type": "object",
        "required": ["query"],
        "additionalProperties": False,
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 8192},
            "k": {"type": "integer", "minimum": 1, "maximum": 100},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=True,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=10_000,
    error_semantics=["1001", "1002", "1004", "2001", "3001"],
)

METRIC_RUN_SPEC = ToolSpec(
    name="metric.run",
    layer=ToolLayer.METRIC,
    params_schema={
        "type": "object",
        "required": ["metric_id"],
        "additionalProperties": False,
        "properties": {
            "metric_id": {"type": "string", "minLength": 1},
            "dataset_version": {"type": "string"},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=False,
    # Metric 负责计算与写入正式结果；对 Agent 而言是「请求执行」，非 Agent 写分
    side_effects=ToolSideEffect.WRITE_RESULT,
    timeout_ms=60_000,
    error_semantics=["1002", "1004", "2002", "2003"],
)

#: §8.2.2：注入与回滚本期不开放，但保留定义以便后续接入时校验器能识别并拒绝
INJECT_SPEC = ToolSpec(
    name="probe.inject",
    layer=ToolLayer.PROBE,
    params_schema={"type": "object", "required": ["docs"]},
    returns_schema={"type": "object"},
    requires_credentials=True,
    requires_operation_auth=True,
    idempotent=False,
    side_effects=ToolSideEffect.INJECT,
    timeout_ms=60_000,
    error_semantics=["1001", "1002", "1004", "3002"],
)


# ---------------------------------------------------------------------------
# Mock 实现
# ---------------------------------------------------------------------------


class MockAuditTool(MockToolBase):
    """返回预置的变更记录与语料统计，模拟 audit 探针的分块响应。"""

    spec = AUDIT_SPEC

    def __init__(self, fixtures: dict[str, Any]) -> None:
        self._fixtures = fixtures

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        scopes = params["scopes"]
        data: dict[str, Any] = {}
        missing: list[str] = []
        for scope in scopes:
            if scope in self._fixtures:
                data[scope] = self._fixtures[scope]
            else:
                # §8.2.2：未授权 scope 可为 null —— 必须显式返回缺失，不能静默当作「无变化」
                missing.append(scope)
                data[scope] = None

        summary = f"audit scopes={scopes} 返回 {len(scopes) - len(missing)} 项，缺失 {missing}"
        return ToolOutput(
            ok=True,
            payload={"scopes": data, "missing_scopes": missing, "is_mock": True},
            summary=summary,
            evidence_source=EvidenceSource.PROBE_RAW,
        )


class FaultyProbeAuditTool(MockToolBase):
    """故障注入版 audit：用于演示「工具失败保留错误、不伪造成功」。"""

    spec = ToolSpec(
        name="probe.audit",
        layer=ToolLayer.PROBE,
        params_schema=AUDIT_SPEC.params_schema,
        returns_schema={"type": "object"},
        requires_credentials=True,
        idempotent=True,
        side_effects=ToolSideEffect.READ_ONLY,
        timeout_ms=30_000,
        error_semantics=["1001", "1002", "1004", "2001"],
    )

    def __init__(self, error_code: int = ProbeErrorCode.TIMEOUT) -> None:
        self._error_code = error_code

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        return ToolOutput(
            ok=False,
            error_code=self._error_code,
            error_message="Mock：audit 探针超时（故障注入，用于验证失败留痕）",
            retryable=True,
            summary="mock audit 故障注入",
        )


class MockRetrieveTool(MockToolBase):
    """返回预置检索片段，模拟 retrieve 探针（只读）。"""

    spec = RETRIEVE_SPEC

    def __init__(self, fixtures: dict[str, Any]) -> None:
        self._fixtures = fixtures

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        k = int(params.get("k", 5))
        chunks = list(self._fixtures.get("chunks", []))[:k]
        return ToolOutput(
            ok=True,
            payload={"query": params["query"], "k": k, "chunks": chunks, "is_mock": True},
            summary=f"retrieve 返回 {len(chunks)} 个片段（Mock）",
            evidence_source=EvidenceSource.PROBE_RAW,
        )


class MockMetricRunTool(MockToolBase):
    """返回预置指标结果，模拟 Metric 执行链路。

    ⚠️ 真实实现中，正式指标必须由 Metric 计算并写入（§8.2.3）。
    这里返回的 ``na`` 状态同样遵守「不支持 ≠ 失败」的纪律（§8.2.3 注）。
    """

    spec = METRIC_RUN_SPEC

    def __init__(self, fixtures: dict[str, Any]) -> None:
        self._fixtures = fixtures

    def _run(self, params: dict[str, Any]) -> ToolOutput:
        metric_id = params["metric_id"]
        result = self._fixtures.get(metric_id)
        if result is None:
            # §3.4.3：能力不支持要如实保留，不能解释成「没发现问题」
            return ToolOutput(
                ok=True,
                payload={
                    "metric_id": metric_id,
                    "status": "N_A",
                    "reason": "Mock：该指标不在本次可用能力清单中",
                    "is_mock": True,
                },
                summary=f"metric {metric_id} 返回 N/A（Mock）",
                evidence_source=EvidenceSource.METRIC_RESULT,
            )
        return ToolOutput(
            ok=True,
            payload={**result, "is_mock": True},
            summary=f"metric {metric_id} 返回点估计（Mock）",
            evidence_source=EvidenceSource.METRIC_RESULT,
        )


# ---------------------------------------------------------------------------
# 工具全集：尚未实现的工具 Spec（占位）
# ---------------------------------------------------------------------------
# 说明：以下 7 个 Spec 依据设计方案 v3.2 §8.2 的语义字段构造**最小可校验版本**；
# 完整 Schema 仍为 [OPEN]（《数据对接清单》§六），待 B 对接后回填调整。
# 参数校验只依赖 core.registry.validate_params 支持的子集（必填/类型/取值范围/enum）。

QUERY_SPEC = ToolSpec(
    name="probe.query",
    layer=ToolLayer.PROBE,
    params_schema={
        "type": "object",
        "required": ["question"],
        "additionalProperties": False,
        "properties": {
            "question": {"type": "string", "minLength": 1, "maxLength": 8192},
            "timeout_ms": {"type": "integer", "minimum": 1},
            "trace": {"type": "boolean"},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=True,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=30_000,
    error_semantics=["1001", "1002", "1004", "2001", "3001"],
)

CAPABILITY_SPEC = ToolSpec(
    name="probe.capability",
    layer=ToolLayer.PROBE,
    params_schema={"type": "object", "properties": {}},
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=1_000,
    error_semantics=["1004"],
)

#: 回滚探针：与 inject 配对使用，清理撤销凭证。需操作授权（§4.6 / PL-07）。
ROLLBACK_SPEC = ToolSpec(
    name="probe.rollback",
    layer=ToolLayer.PROBE,
    params_schema={
        "type": "object",
        "required": ["cleanup_token"],
        "additionalProperties": False,
        "properties": {"cleanup_token": {"type": "string", "minLength": 1}},
    },
    returns_schema={"type": "object"},
    requires_credentials=True,
    requires_operation_auth=True,
    idempotent=False,
    side_effects=ToolSideEffect.INJECT,
    timeout_ms=120_000,
    error_semantics=["1001", "1002", "1004", "2001", "3001"],
)

METRIC_READ_WATERLINE_SPEC = ToolSpec(
    name="metric.read_waterline",
    layer=ToolLayer.METRIC,
    params_schema={
        "type": "object",
        "required": ["metric_id"],
        "additionalProperties": False,
        "properties": {
            "metric_id": {"type": "string", "minLength": 1},
            "system_id": {"type": "string"},
            "dataset_version": {"type": "string"},
            "from": {"type": "string"},
            "to": {"type": "string"},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=30_000,
    error_semantics=["1002", "1004", "2001"],
)

METRIC_LIST_AVAILABLE_SPEC = ToolSpec(
    name="metric.list_available",
    layer=ToolLayer.METRIC,
    params_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "system_id": {"type": "string"},
            "trigger_level": {"type": "string", "enum": ["T0", "T1", "T2", "T3"]},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=10_000,
    error_semantics=["1002", "1004"],
)

DATASET_LIST_SPEC = ToolSpec(
    name="dataset.list",
    layer=ToolLayer.DATASET,
    params_schema={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "dataset_id": {"type": "string"},
            "status": {"type": "string"},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=True,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=10_000,
    error_semantics=["1002", "1004"],
)

REPORT_GENERATE_SPEC = ToolSpec(
    name="report.generate",
    layer=ToolLayer.REPORT,
    params_schema={
        "type": "object",
        "required": ["run_id"],
        "additionalProperties": False,
        "properties": {
            "run_id": {"type": "string", "minLength": 1},
            "format": {"type": "string", "enum": ["md", "html"]},
        },
    },
    returns_schema={"type": "object"},
    requires_credentials=False,
    requires_operation_auth=False,
    idempotent=False,
    side_effects=ToolSideEffect.READ_ONLY,
    timeout_ms=60_000,
    error_semantics=["1002", "1004"],
)


# ---------------------------------------------------------------------------
# 工具全集：未实现工具的占位实现
# ---------------------------------------------------------------------------


class UnimplementedQueryTool(UnimplementedTool):
    spec = QUERY_SPEC
    unimplemented_reason = "本期尚未实现，等待 Probe 模块对接 /probe/v1/query"


class UnimplementedCapabilityTool(UnimplementedTool):
    spec = CAPABILITY_SPEC
    unimplemented_reason = "本期尚未实现，等待 Probe 模块对接 /probe/v1/capability"


class UnimplementedInjectTool(UnimplementedTool):
    spec = INJECT_SPEC
    unimplemented_reason = "本期尚未实现；且无授权票据时不执行注入（REQ-SEC-03 / PL-07）"


class UnimplementedRollbackTool(UnimplementedTool):
    spec = ROLLBACK_SPEC
    unimplemented_reason = "本期尚未实现，等待 Probe 模块对接 /probe/v1/inject:rollback"


class UnimplementedMetricReadWaterlineTool(UnimplementedTool):
    spec = METRIC_READ_WATERLINE_SPEC
    unimplemented_reason = "本期尚未实现，等待 Metric 模块确认 read_waterline 契约"


class UnimplementedMetricListAvailableTool(UnimplementedTool):
    spec = METRIC_LIST_AVAILABLE_SPEC
    unimplemented_reason = "本期尚未实现，等待 Metric 模块确认 list_available 契约"


class UnimplementedDatasetListTool(UnimplementedTool):
    spec = DATASET_LIST_SPEC
    unimplemented_reason = "本期尚未实现，等待 Dataset 模块确认 list 契约"


class UnimplementedReportGenerateTool(UnimplementedTool):
    spec = REPORT_GENERATE_SPEC
    unimplemented_reason = "本期尚未实现，等待 Report 模块确认 generate 契约"


#: 工具全集注册清单（11 个）：§8.2 全部可调用工具。
#: 刻意**不含**禁止项 ``metric.write`` / ``dataset.write`` / ``report.override`` /
#: ``dataset.sample``——它们在设计方案中明确不提供，注册只会污染模型认知。
ALL_TOOL_NAMES: tuple[str, ...] = (
    "probe.query",
    "probe.retrieve",
    "probe.audit",
    "probe.capability",
    "probe.inject",
    "probe.rollback",
    "metric.run",
    "metric.read_waterline",
    "metric.list_available",
    "dataset.list",
    "report.generate",
)

#: 禁止项：设计上不提供，永不注册（保留为常量便于测试与文档引用）。
FORBIDDEN_TOOL_NAMES: tuple[str, ...] = (
    "metric.write",
    "dataset.write",
    "dataset.sample",
    "report.override",
)


def build_mock_registry(
    fixtures: dict[str, Any], *, metric_tool: Tool | None = None,
    probe_tools: Sequence[Tool] | None = None,
) -> tuple[ToolRegistry, list[Tool]]:
    """构造注册了**工具全集**（11 个）的注册表。

    三个已实现的 Mock 工具保留原有行为；其余 8 个以 ``UnimplementedTool`` 占位，
    调用时如实返回 ``1004 NOT_SUPPORTED``，绝不伪造成功。

    默认装配三个 Mock 工具和八个占位工具。传入 probe_tools 时，该集合取代
    默认的只读 Probe。传入 metric_tool 时，以显式提供的实现调用 metric.run。

    返回 ``(registry, tools)``；``tools`` 便于测试直接检查 ``spec``。
    """
    tools: list[Tool] = [
        # 已实现（Mock）
        MockAuditTool(fixtures.get("audit", {})),
        MockRetrieveTool(fixtures.get("retrieve", {})),
        metric_tool if metric_tool is not None else MockMetricRunTool(fixtures.get("metrics", {})),
        # 未实现（占位，返回 1004 NOT_SUPPORTED）
        UnimplementedQueryTool(),
        UnimplementedCapabilityTool(),
        UnimplementedInjectTool(),
        UnimplementedRollbackTool(),
        UnimplementedMetricReadWaterlineTool(),
        UnimplementedMetricListAvailableTool(),
        UnimplementedDatasetListTool(),
        UnimplementedReportGenerateTool(),
    ]
    if metric_tool is not None and metric_tool.spec.name != METRIC_RUN_SPEC.name:
        raise ValueError("metric_tool 必须实现 metric.run")
    if probe_tools is not None:
        read_only_names = {AUDIT_SPEC.name, RETRIEVE_SPEC.name, QUERY_SPEC.name, CAPABILITY_SPEC.name}
        if any(
            tool.spec.name not in read_only_names
            or tool.spec.layer is not ToolLayer.PROBE
            or tool.spec.side_effects is not ToolSideEffect.READ_ONLY
            for tool in probe_tools
        ):
            raise ValueError("probe_tools 只接收现有的只读 Probe")
        tools = [tool for tool in tools if tool.spec.name not in read_only_names]
        tools.extend(probe_tools)
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry, tools


__all__ = [
    "ALL_TOOL_NAMES",
    "AUDIT_SPEC",
    "CAPABILITY_SPEC",
    "DATASET_LIST_SPEC",
    "FORBIDDEN_TOOL_NAMES",
    "INJECT_SPEC",
    "METRIC_LIST_AVAILABLE_SPEC",
    "METRIC_READ_WATERLINE_SPEC",
    "METRIC_RUN_SPEC",
    "MockAuditTool",
    "MockMetricRunTool",
    "MockRetrieveTool",
    "FaultyProbeAuditTool",
    "QUERY_SPEC",
    "REPORT_GENERATE_SPEC",
    "RETRIEVE_SPEC",
    "ROLLBACK_SPEC",
    "UnimplementedCapabilityTool",
    "UnimplementedDatasetListTool",
    "UnimplementedInjectTool",
    "UnimplementedMetricListAvailableTool",
    "UnimplementedMetricReadWaterlineTool",
    "UnimplementedQueryTool",
    "UnimplementedReportGenerateTool",
    "UnimplementedRollbackTool",
    "build_mock_registry",
]
