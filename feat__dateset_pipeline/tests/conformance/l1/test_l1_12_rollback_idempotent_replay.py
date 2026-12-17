"""L1-12 rollback 幂等重放：已清理 token 重放返回零残留报告不报错。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-12")
def test_l1_12_rollback_idempotent_replay() -> None:
    """rollback 幂等重放：已清理 token 重放返回零残留报告不报错。"""
