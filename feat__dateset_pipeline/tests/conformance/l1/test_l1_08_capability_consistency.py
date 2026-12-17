"""L1-08 能力声明一致性：capability 声明支持却返回 1004 判缺陷。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-08")
def test_l1_08_capability_consistency() -> None:
    """能力声明一致性：capability 声明支持却返回 1004 判缺陷。"""
