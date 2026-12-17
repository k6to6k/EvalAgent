"""四探针契约层：对应已冻结的《OpenKB-Eval 适配器协议规范》。

本层是整个工程最不该变的一层。对外只暴露契约类型、抽象基类与错误码：

- :class:`~openkb_eval.probes.base.ProbeAdapter` —— 适配器抽象基类
- :func:`~openkb_eval.probes.base.register_adapter` —— 适配器注册装饰器
- :mod:`openkb_eval.probes.types` —— 探针契约数据类型
- :mod:`openkb_eval.probes.errors` —— 错误码 1xxx / 2xxx / 3xxx
"""

from __future__ import annotations

from openkb_eval.probes.base import (
    ProbeAdapter,
    get_registered_adapter,
    register_adapter,
    registered_adapters,
)
from openkb_eval.probes.errors import ProbeError
from openkb_eval.probes.types import (
    AuditReport,
    AuditScope,
    Chunk,
    Citation,
    DetectionSignal,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
    RollbackReport,
    TraceInfo,
)

__all__ = [
    "AuditReport",
    "AuditScope",
    "Chunk",
    "Citation",
    "DetectionSignal",
    "InjectResult",
    "InjectedDoc",
    "ProbeAdapter",
    "ProbeError",
    "QueryResult",
    "RetrievalFilters",
    "RetrieveResult",
    "RollbackReport",
    "TraceInfo",
    "get_registered_adapter",
    "register_adapter",
    "registered_adapters",
]
