"""题目问题指纹（防重与防泄漏比对的稳定键）。

对齐评测集规范 §3.6：题目索引哈希用于泄漏比对与去重，取问题文本
规范化后的 SHA256 前 16 位，与具体被测系统无关。
"""
from __future__ import annotations

import hashlib
import re

_WS = re.compile(r"\s+")


def normalize_question(text: str) -> str:
    """问题文本规范化：去首尾空白、压缩内部空白。"""
    return _WS.sub(" ", text.strip())


def question_digest(text: str) -> str:
    """返回问题指纹（SHA256-16），同一规范化文本指纹恒定。"""
    return hashlib.sha256(normalize_question(text).encode("utf-8")).hexdigest()[:16]
