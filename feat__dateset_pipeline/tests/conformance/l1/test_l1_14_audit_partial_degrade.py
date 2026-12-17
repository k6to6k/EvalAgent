"""L1-14 audit 分块降级：未授权 scope 块为 None，整体不失败。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-14")
def test_l1_14_audit_partial_degrade() -> None:
    """audit 分块降级：未授权 scope 块为 None，整体不失败。"""
