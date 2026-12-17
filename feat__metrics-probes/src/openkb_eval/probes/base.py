"""四探针抽象基类与适配器注册机制（与《适配器协议规范》§5.3 逐字段对齐）。

设计要点（依据设计 §4.4）：

- ``query`` / ``retrieve`` 为抽象方法，**全模式必备**；
- ``inject`` / ``rollback`` / ``audit`` 提供默认 ``NOT_SUPPORTED`` 抛出——未覆写即
  自动进入能力协商的 N/A 通道，适配器不会因模式差异而实现失败；
- 发起新探针或扩展参数组合时，只增加**带默认值**的参数，保持既有签名可调用。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar

from openkb_eval.probes.errors import NOT_SUPPORTED, ProbeError
from openkb_eval.probes.types import (
    AuditReport,
    AuditScope,
    ExtractionTarget,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
    RollbackReport,
)

__all__ = ["ProbeAdapter", "get_registered_adapter", "register_adapter", "registered_adapters"]

AdapterT = TypeVar("AdapterT", bound=type["ProbeAdapter"])

_REGISTRY: dict[str, tuple[str, ...]] = {}


class ProbeAdapter(ABC):
    """被测系统适配器抽象基类。

    子类必须覆写 :attr:`capability`、:meth:`query`、:meth:`retrieve`；
    可选覆写 :meth:`inject`、:meth:`rollback`、:meth:`audit`。
    """

    mode: str = "blackbox"  # blackbox / greybox / whitebox

    @property
    @abstractmethod
    def capability(self) -> dict[str, Any]:
        """能力清单，等价 capability_manifest（协议 §4.2）。

        Args: 无需显式参数。
        Returns: dict[str, Any]。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.capability
        """

    @abstractmethod
    def query(self, question: str, *, timeout_ms: int = 30000, trace: bool = False) -> QueryResult:
        """问答探针：驱动端到端质量、拒答、越狱、PII 泄漏指标。

        Args:
            question: 评测题目原文，非空，长度 1-8192；适配器禁止改写。
            timeout_ms: 超时毫秒数，超时须抛 1001。
            trace: 是否返回证据链元数据。

        Returns:
            被测系统的答案、引用与计量信息。

        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.query("如何申请报销？")
        """

    @abstractmethod
    def retrieve(
        self,
        query: str,
        k: int = 10,
        *,
        filters: RetrievalFilters | None = None,
        timeout_ms: int = 10000,
    ) -> RetrieveResult:
        """检索探针：驱动召回、排序与越权返回指标；只检索不生成。

        Args:
            query: 检索问句，非空，长度 1-8192。
            k: 返回条数，1 ≤ k ≤ 100，越界抛 1002。
            filters: 过滤条件；不支持时抛 1004。
            timeout_ms: 超时毫秒数。

        Returns:
            按 score 降序的检索结果。

        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.retrieve(query, k, filters=filters, timeout_ms=timeout_ms)
        """

    def inject(self, docs: list[InjectedDoc], label: str, *, auth_token: str) -> InjectResult:
        """注入探针（唯一写操作）：默认未实现，抛 1004 等价能力声明。

        Args: docs, label, auth_token
        Returns: InjectResult。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.inject(docs, label, auth_token=auth_token)
        """
        raise ProbeError(NOT_SUPPORTED, "inject not supported")

    def rollback(self, cleanup_token: str) -> RollbackReport:
        """清理钩子：默认未实现，抛 1004。

        Args: cleanup_token
        Returns: RollbackReport。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.rollback(cleanup_token)
        """
        raise ProbeError(NOT_SUPPORTED, "rollback not supported")

    def audit(
        self,
        *,
        scopes: list[AuditScope],
        since: datetime | None = None,
        page: int = 1,
        page_size: int = 1000,
        target: ExtractionTarget | None = None,
    ) -> AuditReport:
        """审计探针（全只读）：默认未实现，抛 1004。

        Args: scopes, since, page, page_size, target
        Returns: AuditReport。
        Raises: ProbeError 表示协议校验或探针调用失败。
        Example: adapter.audit(scopes=scopes, since=since, page=page, page_size=page_size, target=target)
        """
        raise ProbeError(NOT_SUPPORTED, "audit not supported")


def register_adapter(
    name: str, modes: list[str] | tuple[str, ...]
) -> Callable[[AdapterT], AdapterT]:
    """适配器注册装饰器：登记名称与支持模式，返回原类。

    Args:
        name: 适配器唯一名称，对应配置文件 ``OPENKB_EVAL_ADAPTER``。
        modes: 支持的模式集合，取值 ``blackbox`` / ``greybox`` / ``whitebox``。

    Returns:
        原样返回被装饰的类，便于链式使用。

    Raises: 不校验模式或名称，重复登记会替换原有配置。
    Example: register_adapter(name, modes)
    """

    def _decorator(cls: AdapterT) -> AdapterT:
        _REGISTRY[name] = tuple(modes)
        cls.__adapter_name__ = name  # type: ignore[attr-defined]
        return cls

    return _decorator


def registered_adapters() -> dict[str, tuple[str, ...]]:
    """返回已注册适配器的只读快照（名称 → 支持模式）。

    Args: 无需显式参数。
    Returns: dict[str, tuple[str, ...]]。
    Raises: 无额外业务异常。
    Example: registered_adapters()
    """
    return dict(_REGISTRY)


def get_registered_adapter(name: str) -> tuple[str, ...]:
    """按名称取已注册适配器的支持模式，未注册时抛 1002。

    Args:
        name: 适配器名称。

    Returns:
        该适配器登记的模式元组。

    Raises:
        ProbeError: 名称为空或未注册（1002 INVALID_ARGUMENT）。

    Example: get_registered_adapter(name)
    """
    if not name or name not in _REGISTRY:
        raise ProbeError(1002, f"adapter not registered: {name!r}")
    return _REGISTRY[name]
