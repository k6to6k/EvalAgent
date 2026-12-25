"""对外脱敏：PII、业务单据与技术细节的统一口径。"""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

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
