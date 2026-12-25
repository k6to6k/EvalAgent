"""现有解析器的字段与错误约定快照；不替代validation的形状校验。"""

from __future__ import annotations

from typing import Any

WIRE_CONTRACT_VERSION = "wire-normalization-v1"


def contract_snapshot() -> dict[str, Any]:
    """导出当前协议约束，供兼容性对照。

    Args: 无需显式参数。
    Returns: dict[str, Any]。
    Raises: 无额外业务异常。
    Example: contract_snapshot()
    """
    return {
        "version": WIRE_CONTRACT_VERSION,
        "envelope": {
            "success": ["ok", "data", "probe_version"],
            "failure": ["ok", "error.code", "error.message", "probe_version"],
        },
        "aliases": {
            "capability.probe_version_manifest": "capability.probe_version",
            "audit.acl_model": "audit.acl_model_digest",
        },
        "alias_conflict": "同时提供时必须一致，否则拒收，不猜优先级",
        "missing_reasons": {
            "document": "corpus_stats.document_meta[].missing_reason",
            "audit_block": "detail",
            "metric": "reason",
        },
        "error_codes": {
            "1001": "timeout",
            "1002": "invalid_argument",
            "1003": "version_mismatch",
            "1004": "not_supported",
            "2001": "retrieval_failed",
            "2002": "quota_exhausted",
            "2003": "internal_error",
            "2004": "data_unavailable",
            "3001": "auth_failed",
            "3002": "policy_rejected",
        },
        "retry": {
            "codes": [1001, 2001, 2002, 2003],
            "maximum_retries": 3,
            "explicit_false": "禁止重试",
            "write_operations": "不盲目重试注入",
        },
        "absence": {
            "refusal": "J04三级回退",
            "acl_label": "不得用SDK默认public补作原始证据",
            "generation_context": "缺当次实际快照则忠实度N/A",
        },
    }
