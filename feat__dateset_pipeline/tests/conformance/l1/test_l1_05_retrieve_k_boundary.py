"""L1-05 retrieve k 边界：k=1/k=100 合法；k=0/k=101 返回 1002。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-05")
def test_l1_05_retrieve_k_boundary() -> None:
    """retrieve k 边界：k=1/k=100 合法；k=0/k=101 返回 1002。"""
