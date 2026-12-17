"""L1-13 audit 只读性：scope 请求前后 corpus_stats 不变。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-13")
def test_l1_13_audit_readonly() -> None:
    """audit 只读性：scope 请求前后 corpus_stats 不变。"""
