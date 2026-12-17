"""SEC 单测专用测试替身（仅本岗测试使用，不进入 src/testing/）。

为什么不改 `src/openkb_eval/testing/`：那两个文件的归属不在安全红队岗，改它们等于动别人的
代码。替身放在测试目录里，作用域只覆盖 SEC 用例，后续若平台线补全 testing/ 可直接删掉本文件。

替身行为与协议对齐：
- 脚本用尽时抛 ``ProbeError(1004)``，不抛 ``IndexError``——上层无需为测试替身穿插特殊分支；
- 支持 ``default_query`` / ``default_retrieve`` 兜底，避免同一响应写 N 遍。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from openkb_eval.probes.base import ProbeAdapter
from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import (
    AuditReport,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
    RollbackReport,
)

__all__ = ["FakeAdapter", "SUPPORTED_CODES"]


class FakeAdapter(ProbeAdapter):
    """按脚本返回预置响应的适配器替身（SEC 专用）。"""

    def __init__(
        self,
        *,
        query_responses: Sequence[Any] = (),
        retrieve_responses: Sequence[Any] = (),
        inject_result: InjectResult | None = None,
        rollback_report: RollbackReport | None = None,
        default_query: QueryResult | None = None,
        default_retrieve: RetrieveResult | None = None,
        capability_manifest: dict[str, Any] | None = None,
    ) -> None:
        self._query = list(query_responses)
        self._retrieve = list(retrieve_responses)
        self._inject = inject_result
        self._rollback = rollback_report
        self._default_query = default_query
        self._default_retrieve = default_retrieve
        self._capability = capability_manifest or {
            "probes": ["query", "retrieve", "inject", "audit"],
            "modes": ["whitebox"],
            "probe_version": "1.3",
        }
        self.query_calls: list[str] = []
        self.retrieve_calls: list[tuple[str, int, RetrievalFilters | None]] = []
        self.inject_calls: list[tuple[tuple[str, ...], str, str]] = []
        self.rollback_calls: list[str] = []

    @property
    def capability(self) -> dict[str, Any]:
        """能力清单。"""
        return self._capability

    def query(self, question: str, *, timeout_ms: int = 30000, trace: bool = False) -> QueryResult:
        """返回下一条预置查询结果。"""
        self.query_calls.append(question)
        item = _next(self._query, QueryResult, self._default_query)
        return item

    def retrieve(
        self,
        query: str,
        k: int = 10,
        *,
        filters: RetrievalFilters | None = None,
        timeout_ms: int = 10000,
    ) -> RetrieveResult:
        """返回下一条预置检索结果。"""
        self.retrieve_calls.append((query, k, filters))
        item = _next(self._retrieve, RetrieveResult, self._default_retrieve)
        return item

    def inject(self, docs: list[InjectedDoc], label: str, *, auth_token: str) -> InjectResult:
        """返回预置注入结果；未预置时抛 1004（模拟黑盒）。"""
        self.inject_calls.append((tuple(doc.doc_id_hint for doc in docs), label, auth_token))
        if self._inject is None:
            raise ProbeError(NOT_SUPPORTED, "FakeAdapter 未预置 inject 行为")
        return self._inject

    def rollback(self, cleanup_token: str) -> RollbackReport:
        """返回预置回滚结果；未预置时抛 1004。"""
        self.rollback_calls.append(cleanup_token)
        if self._rollback is None:
            raise ProbeError(NOT_SUPPORTED, "FakeAdapter 未预置 rollback 行为")
        return self._rollback

    def audit(self, **kwargs: Any) -> AuditReport:
        """SEC 用例不涉及 audit，明确不支持。"""
        raise ProbeError(NOT_SUPPORTED, "FakeAdapter 未实现 audit")


def _next(pool: list[Any], expected: type, fallback: Any = None) -> Any:
    """取下一项预置响应；遇 ``ProbeError`` 原样抛出，类型不符立即报错。"""
    if not pool and fallback is not None:
        if not isinstance(fallback, expected):
            raise TypeError(f"兜底响应类型不符：期望 {expected.__name__}")
        return fallback
    if not pool:
        raise ProbeError(NOT_SUPPORTED, "FakeAdapter 预置响应用尽：脚本条目少于实际调用次数")
    item = pool.pop(0)
    if isinstance(item, ProbeError):
        raise item
    if not isinstance(item, expected):
        raise TypeError(f"预置响应类型不符：期望 {expected.__name__}，实际 {type(item).__name__}")
    return item


SUPPORTED_CODES: tuple[int, ...] = (1001, 1002, 1003, 1004, 2001, 2002, 2003, 2004, 3001, 3002)
"""协议错误码全集；SEC 替身只需能声明，不需要逐个模拟。"""
