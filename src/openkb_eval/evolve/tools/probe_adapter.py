"""Agent 只读 Probe → 主项目共享适配器的桥。

Agent 与指标计算共用 ``adapters/*/adapter.yaml`` 里的端点、鉴权、模板和响应
归一化配置；这里只负责把共享适配器的 ``BaseAdapter`` 结果投影成 Agent 已有的
``ReadOnlyProbeObservation``，不再新增一个 Agent 专用的 Probe HTTP 服务。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from openkb_eval.agent_core.errors import ConfigError, ToolCallFailed
from openkb_eval.core.errors import ProbeError as SharedAdapterError
from openkb_eval.evolve.tools.probe_http import HttpxReadOnlyProbeTransport
from openkb_eval.evolve.tools.probe_protocol import (
    build_probe_request,
    parse_probe_response,
)

_READ_ONLY_PROBES = frozenset({"query", "retrieve", "audit"})


def _clean_optional(data: dict[str, Any], *keys: str) -> None:
    for key in keys:
        if data.get(key) is None:
            data.pop(key, None)


class SharedAdapterReadOnlyProbeTransport(HttpxReadOnlyProbeTransport):
    """只读 Probe 桥；底层传输是主项目已注册的共享适配器。

    继承 Agent 既有 transport 是为了复用 ``bind_tool`` 的只读工具封装、证据摘要
    和 ``parse_probe_response`` 的协议边界校验；不会使用父类为 HTTP 模式创建的
    客户端，但会调用受控的 ``call`` 重写。共享适配器实例由调用者传入，Agent 永远
    只暴露 query / retrieve / audit，不能从配置获得 inject / rollback 写能力。
    """

    def __init__(
        self,
        adapter: Any,
        *,
        kb: str | None = None,
        is_mock: bool = False,
        query_timeout_ms: int = 30000,
        retrieve_timeout_ms: int = 10000,
        audit_timeout_ms: int = 15000,
        capability_timeout_ms: int = 5000,
    ) -> None:
        base_url = str(getattr(adapter, "base_url", "") or "").strip()
        if not base_url:
            raise ConfigError(
                "共享适配器缺少 base_url，无法建立 Agent Probe 桥",
                error_code="PROBE_ADAPTER_CONFIG_INVALID",
            )
        super().__init__(
            base_url,
            "shared-adapter",
            is_mock=is_mock,
            kb=kb,
            query_timeout_ms=query_timeout_ms,
            retrieve_timeout_ms=retrieve_timeout_ms,
            audit_timeout_ms=audit_timeout_ms,
            capability_timeout_ms=capability_timeout_ms,
        )
        self.adapter = adapter

    def _version(self) -> str:
        manifest = self.adapter.capability()
        return str(manifest.probe_version)

    def _capability_data(self, manifest: Any, version: str) -> dict[str, Any]:
        data = dict(manifest.to_dict())
        data["probes"] = [p for p in data.get("probes", []) if p in _READ_ONLY_PROBES]
        data["probe_version"] = version
        if self._kb is not None:
            data["default_kb"] = self._kb
        return data

    def _invoke_adapter(
        self, tool: str, params: Mapping[str, Any], *, timeout_ms: int,
    ) -> tuple[dict[str, Any], str]:
        adapter = self.adapter
        manifest = adapter.capability()
        version = str(manifest.probe_version)
        layer = adapter.probe_layer
        if tool == "probe.capability":
            return self._capability_data(manifest, version), version
        if tool == "probe.query":
            result = layer.query(
                str(params["question"]),
                timeout_ms=timeout_ms,
                trace=bool(params.get("trace", False)),
                kb=self._kb,
            )
            data = dict(result.to_dict())
            _clean_optional(data, "trace", "kb", "refusal_reason")
            return data, str(result.probe_version or version)
        if tool == "probe.retrieve":
            filters = params.get("filters") if isinstance(params.get("filters"), Mapping) else {}
            # fg_whitebox 的请求模板用 {role} 表达权限上下文；Agent 的通用协议把
            # 它放在 filters.acl_context。旧 8092 做了同样的映射，这里保持一致。
            role = filters.get("acl_context") if isinstance(filters, Mapping) else None
            extra: dict[str, Any] = {}
            if isinstance(role, str) and role:
                extra["role"] = role
            result = layer.retrieve(
                str(params["query"]),
                k=int(params.get("k", 10)),
                filters=dict(filters),
                timeout_ms=timeout_ms,
                **extra,
            )
            data = dict(result.to_dict())
            _clean_optional(data, "kb", "trace_info")
            for chunk in data.get("chunks", []):
                if isinstance(chunk, dict):
                    _clean_optional(chunk, "acl_label", "chunk_id")
            if not data.get("scored", True) and data.get("score_source") != "unavailable":
                data["score_source"] = "unavailable"
            return data, str(result.probe_version or version)
        if tool == "probe.audit":
            result = layer.audit(
                list(params.get("scopes", [])),
                since=params.get("since"),
                timeout_ms=timeout_ms,
            )
            data = dict(result.to_dict())
            _clean_optional(data, "trace_info", "kb")
            return data, str(result.probe_version or version)
        raise ConfigError(
            f"共享适配器不支持工具：{tool}", error_code="PROBE_TOOL_UNSUPPORTED",
        )

    def call(
        self, tool: str, params: Mapping[str, Any], *, timeout_ms: int,
    ) -> Any:
        if self._closed:
            raise ConfigError("共享适配器 Probe 桥已关闭", error_code="PROBE_HTTP_CLOSED")
        request = build_probe_request(tool, params, default_timeout_ms=timeout_ms)
        call_id = str(uuid4())
        started = datetime.now(UTC).isoformat()
        self.requests_started += 1
        try:
            data, version = self._invoke_adapter(
                tool, request.body() or {}, timeout_ms=timeout_ms,
            )
        except ToolCallFailed:
            raise
        except SharedAdapterError as exc:
            raise ToolCallFailed(
                f"共享适配器 {tool} 失败：{exc.message}",
                probe=tool,
                error_code=str(getattr(exc, "code", 2003)),
                detail={
                    "call_id": call_id,
                    "retryable": bool(getattr(exc, "retryable", False)),
                    "is_mock": self.is_mock,
                    "error_origin": "SHARED_ADAPTER",
                },
            ) from None
        except Exception as exc:  # noqa: BLE001 - 适配器契约拒收时映射为工具失败
            raise ToolCallFailed(
                f"共享适配器 {tool} 调用失败：{type(exc).__name__}",
                probe=tool,
                error_code="2003",
                detail={
                    "call_id": call_id,
                    "retryable": False,
                    "is_mock": self.is_mock,
                    "error_origin": "SHARED_ADAPTER",
                },
            ) from None
        envelope = {"ok": True, "probe_version": version, "data": data}
        observation = parse_probe_response(
            request, 200, envelope,
            is_mock=self.is_mock, call_id=call_id,
            started_at=started, ended_at=datetime.now(UTC).isoformat(),
        )
        if self._kb is not None and observation.ok:
            payload = observation.data()
            field = "default_kb" if tool == "probe.capability" else "kb"
            if tool == "probe.capability" or field in payload:
                if payload.get(field) != self._kb:
                    raise ToolCallFailed(
                        "Probe 回包未确认本次绑定的知识库", probe=tool,
                        error_code="PROBE_TARGET_MISMATCH",
                        detail={
                            "field": field, "call_id": call_id, "retryable": False,
                            "is_mock": self.is_mock, "error_origin": "LOCAL_PROTOCOL",
                        },
                    ) from None
        return observation

    def close(self) -> None:
        if not self._closed:
            try:
                self.adapter.close()
            finally:
                super().close()


__all__ = ["SharedAdapterReadOnlyProbeTransport"]
