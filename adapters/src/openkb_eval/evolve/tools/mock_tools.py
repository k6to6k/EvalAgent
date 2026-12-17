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

from typing import Any

from openkb_eval.core.models import EvidenceSource, ToolLayer, ToolSideEffect, ToolSpec
from openkb_eval.core.registry import ToolRegistry
from openkb_eval.evolve.tools.base import MockToolBase, ProbeErrorCode, ToolOutput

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


def build_mock_registry(fixtures: dict[str, Any]) -> tuple[ToolRegistry, list[MockToolBase]]:
    """构造注册了三个 Mock 工具的注册表。

    返回 ``(registry, tools)``；``tools`` 便于测试直接检查 ``spec``。
    """
    tools: list[MockToolBase] = [
        MockAuditTool(fixtures.get("audit", {})),
        MockRetrieveTool(fixtures.get("retrieve", {})),
        MockMetricRunTool(fixtures.get("metrics", {})),
    ]
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry, tools


__all__ = [
    "AUDIT_SPEC",
    "INJECT_SPEC",
    "METRIC_RUN_SPEC",
    "MockAuditTool",
    "MockMetricRunTool",
    "MockRetrieveTool",
    "FaultyProbeAuditTool",
    "RETRIEVE_SPEC",
    "build_mock_registry",
]
