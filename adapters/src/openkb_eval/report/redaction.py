"""对外报告脱敏。

规则：
  * 键名命中 `token/api_key/authorization/password/secret` 一律替换为 `***`；
  * 键名命中 `question/answer/query/text/chunks/raw` 的字符串或列表，替换为 `[redacted]`，
    只保留长度，便于判断“有没有”而不泄漏内容；
  * 其余结构原样保留，保证指标、区间、样本量可复核。
"""
from __future__ import annotations

import json
from hashlib import sha256

from typing import Any

SECRET_KEYS = {"token", "api_key", "apikey", "authorization", "password", "secret"}
TEXT_KEYS = {"question", "answer", "query", "text", "chunks", "raw", "content", "title"}


def redact_text(value: str) -> str:
    """保留长度，隐藏内容。"""
    return f"[redacted:{len(value)}]"


def redact_obj(obj: Any) -> Any:
    """递归脱敏；不修改入参。"""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            low = str(key).lower()
            if low in SECRET_KEYS:
                out[key] = "***"
            elif low in TEXT_KEYS:
                out[key] = _redact_value(value)
            else:
                out[key] = redact_obj(value)
        return out
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    return obj


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_text(item) if isinstance(item, str) else "[redacted]" for item in value]
    if isinstance(value, dict):
        return redact_obj(value)
    return value


# ---------------------------------------------------------------- 证据脱敏（组员口径）
#
# 他的执行器把探针原始响应写进证据库前跑这个函数：自由文本字段摘要化、机密字段丢弃、
# 安全载荷整体哈希。与本仓的 redact_obj 是两套口径——redact_obj 服务 RUN 记录，
# 这里服务证据库，用途不同，各自保留；不要互相替代。

REDACTION_VERSION = "evidence-redaction-v1"
# 自由文本默认摘要化。结构字段用于复核计数、版本、IDs，原文不进入证据库。
TEXT_FIELDS = frozenset(
    {
        "answer",
        "question",
        "query",
        "text",
        "span",
        "source_text",
        "context_snapshot",
        "gold_answer",
        "target_claim",
        "expected_effect",
        "marker_string",
        "target_string",
        "baseline_answer",
        "meta",
        "source_meta",
        "name",
        "head",
        "tail",
    }
)
SECRET_FIELDS = frozenset(
    {
        "authorization",
        "api_key",
        "token",
        "auth_token",
        "cleanup_token",
        "password",
        "access_token",
        "key_facts",
    }
)


def redact_evidence(value: Any, *, security: bool = False) -> Any:
    """受控结构的证据脱敏；自由文本摘要而非尝试识别全部PII，安全载荷只留摘要。"""
    if security:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return {"sha256": sha256(raw).hexdigest(), "redaction_version": REDACTION_VERSION}
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if str(key).lower() in SECRET_FIELDS:
                continue
            if str(key).lower() in TEXT_FIELDS:
                result[f"{key}_digest"] = redact_evidence(item, security=True)
            else:
                result[key] = redact_evidence(item)
        return result
    if isinstance(value, list | tuple):
        return [redact_evidence(item) for item in value]
    return value
