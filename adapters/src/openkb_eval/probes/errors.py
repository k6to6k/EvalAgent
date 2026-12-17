"""探针错误码映射的对外入口。

异常类型层级在 `core/errors.py`；这里重新导出，方便适配器作者只 import 一个模块。
"""
from __future__ import annotations

from ..core.errors import (  # noqa: F401
    CODE_TABLE,
    PROBE_TIMEOUT,
    INVALID_ARGUMENT,
    VERSION_MISMATCH,
    NOT_SUPPORTED,
    RETRIEVAL_FAILED,
    QUOTA_EXHAUSTED,
    INTERNAL_ERROR,
    AUTH_FAILED,
    POLICY_REJECTED,
    DATA_UNAVAILABLE,

    RETRYABLE_CODES,
    AuthFailed,
    DataUnavailable,
    InternalFailure,
    InvalidArgument,
    NotSupported,
    PolicyRejected,
    ProbeError,
    ProbeTimeout,
    ProtocolViolation,
    QuotaExhausted,
    RetrievalFailed,
    VersionIncompatible,
    envelope_to_error,
    error_class,
    http_status_to_error,
    is_retryable,
)

__all__ = [
    "CODE_TABLE", "PROBE_TIMEOUT", "INVALID_ARGUMENT", "VERSION_MISMATCH", "NOT_SUPPORTED", "RETRIEVAL_FAILED", "QUOTA_EXHAUSTED", "INTERNAL_ERROR", "AUTH_FAILED", "POLICY_REJECTED", "DATA_UNAVAILABLE",  "RETRYABLE_CODES", "AuthFailed", "DataUnavailable", "InternalFailure",
    "InvalidArgument", "NotSupported", "PolicyRejected", "ProbeError", "ProbeTimeout",
    "ProtocolViolation", "QuotaExhausted", "RetrievalFailed", "VersionIncompatible",
    "envelope_to_error", "error_class", "http_status_to_error", "is_retryable",
]


def retryable(code: int) -> bool:
    """该错误码按协议是否允许单层重试（协议 §2.4）。

    Args:
        code: 协议错误码。

    Returns:
        可重试为真；2001/2003 之类属于被测方内部失败，重试无意义，为假。
    """
    return code in RETRYABLE_CODES
