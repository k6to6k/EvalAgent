"""L1-11 rollback 零残留：residual=0，cleaned_ids 与 accepted_ids 对账。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-11")
def test_l1_11_rollback_zero_residual() -> None:
    """rollback 零残留：residual=0，cleaned_ids 与 accepted_ids 对账。"""
