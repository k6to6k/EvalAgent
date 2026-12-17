"""证据摘要：对任意结构化对象求稳定 sha256。

只用于**证明内容未被改动**（探针响应摘要、请求摘要、映射摘要），
不做脱敏也不做语义解释。同一对象必须得到同一摘要，
因此排序固定、``default=str`` 兜底非 JSON 类型。
"""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

__all__ = ["digest"]


def digest(value: Any) -> str:
    """结构化对象的稳定 sha256 摘要。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return sha256(raw).hexdigest()
