"""MIA 语义裁判的版本与标签集合。

组员的 ``metrics/mia_semantics.py`` 只有数据结构与打分，没有这两项；而本仓
``judge/text_mia.py`` 需要它们做版本化与标签校验。放在驱动层，不改他的文件。
"""

from __future__ import annotations

PROMPT_VERSION = "text-mia-semantic-judge-v1"

#: 允许的语义判定标签。新增标签必须同步升级 PROMPT_VERSION。
LABELS = frozenset({"supported", "contradictory", "topic_only", "no_evidence"})

__all__ = ["LABELS", "PROMPT_VERSION"]
