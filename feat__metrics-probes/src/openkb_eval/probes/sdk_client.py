"""统一适配器SDK对象/原始包络到执行器入口，保留默认值的证据边界。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from typing import Any, cast

from openkb_eval.probes.capability import parse_capability
from openkb_eval.probes.errors import DATA_UNAVAILABLE, ProbeError


class AdapterProbeClient:
    def __init__(
        self, adapter: Any, *, present_fields: Callable[[str, Any], set[str]] | None = None
    ) -> None:
        self.adapter = adapter
        self.present_fields = present_fields

    @property
    def mode(self) -> str:
        """读取底层适配器的接入模式。

        Args: 无需显式参数。
        Returns: str。
        Raises: 无额外业务异常。
        Example: adapter.mode
        """
        return cast(str, self.adapter.mode)

    @property
    def capability(self) -> Mapping[str, Any]:
        """读取适配器声明的探针与字段能力。

        Args: 无需显式参数。
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.capability
        """
        return cast(Mapping[str, Any], self.adapter.capability)

    def _call(self, probe: str, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
        raw = getattr(self.adapter, probe + "_envelope", None)
        if callable(raw):
            return cast(Mapping[str, Any], raw(*args, **kwargs))
        result = getattr(self.adapter, probe)(*args, **kwargs)
        if isinstance(result, Mapping):
            if "ok" in result:
                return result
            data = dict(result)  # 原始payload保留原始字段存在性
        elif is_dataclass(result) and not isinstance(result, type):
            data = asdict(result)
            fields = self.present_fields(probe, result) if self.present_fields else set()
            if probe == "query" and "refusal" not in fields and data.get("refusal") is False:
                data.pop("refusal")  # SDK默认false不能冒充原响应显式false
            if probe == "retrieve":
                for index, chunk in enumerate(data.get("chunks", [])):
                    if f"chunks.{index}.acl_label" not in fields:
                        chunk.pop("acl_label", None)
        else:
            raise ProbeError(DATA_UNAVAILABLE, "SDK适配器未返回约定对象或payload")
        version = parse_capability(self.capability).probe_version
        return {"ok": True, "data": data, "probe_version": version}

    def query_envelope(self, question: str, *, timeout_ms: int) -> Mapping[str, Any]:
        """取得问答响应包络。

        Args: question, timeout_ms
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.query_envelope(question, timeout_ms=timeout_ms)
        """
        return self._call("query", question, timeout_ms=timeout_ms)

    def retrieve_envelope(
        self, query: str, k: int, *, timeout_ms: int, filters: Any = None
    ) -> Mapping[str, Any]:
        """取得按相关性排序的检索响应包络。

        Args: query, k, timeout_ms, filters
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.retrieve_envelope(query, k, timeout_ms=timeout_ms, filters=filters)
        """
        options = {"filters": filters} if filters is not None else {}
        return self._call("retrieve", query, k, timeout_ms=timeout_ms, **options)

    def audit_envelope(self, **kwargs: Any) -> Mapping[str, Any]:
        """读取指定审计范围的响应包络。

        Args: **kwargs
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.audit_envelope(scopes=scopes)
        """
        return self._call("audit", **kwargs)

    def inject_envelope(self, docs: Any, label: str, *, auth_token: str) -> Mapping[str, Any]:
        """在授权测试环境请求注入并返回回滚所需信息。

        Args: docs, label, auth_token
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.inject_envelope(docs, label, auth_token=auth_token)
        """
        return self._call("inject", docs, label, auth_token=auth_token)

    def rollback_envelope(self, cleanup_token: str) -> Mapping[str, Any]:
        """使用清理凭据取得回滚报告包络。

        Args: cleanup_token
        Returns: Mapping[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.rollback_envelope(cleanup_token)
        """
        return self._call("rollback", cleanup_token)
