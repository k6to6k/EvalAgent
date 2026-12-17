"""统一适配器SDK对象/原始包络到执行器入口，保留默认值的证据边界。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, is_dataclass
from typing import Any, NoReturn, cast

from openkb_eval.probes.capability_assess import parse_capability
from openkb_eval.probes.errors import DATA_UNAVAILABLE, ProbeError





class AdapterProbeClient:
    def __init__(
        self, adapter: Any, *, present_fields: Callable[[str, Any], set[str]] | None = None
    ) -> None:
        self.adapter = adapter
        self.present_fields = present_fields

    @property
    def mode(self) -> str:
        return cast(str, self.adapter.mode)

    @property
    def capability(self) -> Mapping[str, Any]:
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
            _raise_protocol(DATA_UNAVAILABLE, "SDK适配器未返回约定对象或payload")
        version = parse_capability(self.capability).probe_version
        return {"ok": True, "data": data, "probe_version": version}

    def query_envelope(self, question: str, *, timeout_ms: int) -> Mapping[str, Any]:
        return self._call("query", question, timeout_ms=timeout_ms)

    def retrieve_envelope(
        self, query: str, k: int, *, timeout_ms: int, filters: Any = None
    ) -> Mapping[str, Any]:
        options = {"filters": filters} if filters is not None else {}
        return self._call("retrieve", query, k, timeout_ms=timeout_ms, **options)

    def audit_envelope(self, **kwargs: Any) -> Mapping[str, Any]:
        return self._call("audit", **kwargs)

    def inject_envelope(self, docs: Any, label: str, *, auth_token: str) -> Mapping[str, Any]:
        return self._call("inject", docs, label, auth_token=auth_token)

    def rollback_envelope(self, cleanup_token: str) -> Mapping[str, Any]:
        return self._call("rollback", cleanup_token)

def _raise_protocol(code: int, message: str) -> "NoReturn":
    """按协议错误码抛本仓对应的异常子类。

    组员那份是 ``ProbeError(code, message)`` 两参构造；本仓 ProbeError 只收 message、
    码由子类固定。这里用 ``error_class`` 转换一次，语义（码 + 人话）不变。
    """
    from ..core.errors import error_class

    raise error_class(code)(message)

