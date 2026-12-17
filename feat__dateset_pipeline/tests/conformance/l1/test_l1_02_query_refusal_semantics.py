"""L1-02 query 拒答语义：refusal=true 正常返回不抛错。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-02")
def test_l1_02_query_refusal_semantics() -> None:
    """query 拒答语义：refusal=true 正常返回不抛错。"""
