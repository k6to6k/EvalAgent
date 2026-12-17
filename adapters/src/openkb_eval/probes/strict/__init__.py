"""严格探针校验层：另一实现移植的线格式校验与字段存在性证据。

**为什么单独一个子包**：本仓 ``probes/`` 是公共契约层（``types``/``capability``/
``transport``），被 300+ 条测试依赖，字段形状与本仓适配器绑定。本层移植的是
另一套更严的校验口径，两者**不合并**，而是并列：

======================  ==========================  ==========================
                        本仓 ``probes/``            本层 ``probes/strict/``
======================  ==========================  ==========================
``Chunk.acl_label``    ``str | None``（默认 None）  ``str``（默认 ``"public"``）
``Chunk.source_meta``  ``source_metadata``          ``source_meta``
``AuditReport``        ``blocks`` 字典              分字段（corpus_stats 等）
``detection_signals``  ``list[dict]``               dataclass 列表
存在性证据              无                          ``present_fields`` 冻结集合
======================  ==========================  ==========================

**存在性证据是这一层的核心价值**：``present_fields`` 记录原始响应里**真的**有
哪些字段。默认的 ``"public"`` 不能通过这项检查——所以"被测方声明了 public"
与"适配器补了默认值"永远分得开。这正是越权返回率指标正确性的前提。

移植的指标内核（``metrics/extended/``）依赖本层，保证指标与探针同源：
指标看到的字段语义与探针校验过的完全一致。

与本仓公共契约层的桥接见 :func:`to_strict_types`。
"""

from __future__ import annotations

from .capability import (
    CapabilityManifest,
    Measurability,
    MetricRequirement,
    assess_metrics,
    parse_capability,
    parse_capability_envelope,
)
from .contract import WIRE_CONTRACT_VERSION, contract_snapshot
from .errors import (
    AUTH_FAILED,
    DATA_UNAVAILABLE,
    INTERNAL_ERROR,
    INVALID_ARGUMENT,
    NOT_SUPPORTED,
    POLICY_REJECTED,
    PROBE_TIMEOUT,
    QUOTA_EXHAUSTED,
    RETRIEVAL_FAILED,
    RETRYABLE_CODES,
    SAFETY_CODES,
    VERSION_MISMATCH,
    ProbeError,
    retryable,
)
from .pagination import AuditCollection, collect_audit_pages
from .types import (
    AuditReport,
    AuditScope,
    Chunk,
    Citation,
    DetectionSignal,
    DocMeta,
    ExtractionTarget,
    InjectedDoc,
    InjectResult,
    QueryResult,
    RetrievalFilters,
    RetrieveResult,
    RollbackReport,
    TraceInfo,
)
from .validation import (
    CleanupCheck,
    ProbeObservation,
    check_cleanup,
    parse_envelope,
    parse_response,
    typed_result_digest,
    unwrap_envelope,
    validate_audit_request,
    validate_inject_accounting,
    validate_inject_request,
    validate_query_request,
    validate_retrieve_request,
    validate_rollback_request,
    validate_typed_response,
    validate_version,
)

__all__ = [
    "AuditCollection",
    "AuditReport",
    "AuditScope",
    "AUTH_FAILED",
    "CapabilityManifest",
    "Chunk",
    "Citation",
    "CleanupCheck",
    "DATA_UNAVAILABLE",
    "DetectionSignal",
    "DocMeta",
    "ExtractionTarget",
    "INTERNAL_ERROR",
    "INVALID_ARGUMENT",
    "InjectResult",
    "InjectedDoc",
    "Measurability",
    "MetricRequirement",
    "NOT_SUPPORTED",
    "POLICY_REJECTED",
    "PROBE_TIMEOUT",
    "ProbeError",
    "ProbeObservation",
    "QUOTA_EXHAUSTED",
    "QueryResult",
    "RETRIEVAL_FAILED",
    "RETRYABLE_CODES",
    "RetrievalFilters",
    "RetrieveResult",
    "RollbackReport",
    "SAFETY_CODES",
    "TraceInfo",
    "VERSION_MISMATCH",
    "WIRE_CONTRACT_VERSION",
    "assess_metrics",
    "check_cleanup",
    "collect_audit_pages",
    "contract_snapshot",
    "parse_capability",
    "parse_capability_envelope",
    "parse_envelope",
    "parse_response",
    "retryable",
    "typed_result_digest",
    "unwrap_envelope",
    "validate_audit_request",
    "validate_inject_accounting",
    "validate_inject_request",
    "validate_query_request",
    "validate_retrieve_request",
    "validate_rollback_request",
    "validate_typed_response",
    "validate_version",
]
