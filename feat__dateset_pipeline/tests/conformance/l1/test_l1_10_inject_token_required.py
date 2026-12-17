"""L1-10 inject 令牌强制：auth_token 缺失/无效返回 3001。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-10")
def test_l1_10_inject_token_required() -> None:
    """inject 令牌强制：auth_token 缺失/无效返回 3001。"""
