"""L1-09 inject 幂等键：同 (label, doc_id_hint) 重复注入返回同一 doc_id。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-09")
def test_l1_09_inject_idempotent_key() -> None:
    """inject 幂等键：同 (label, doc_id_hint) 重复注入返回同一 doc_id。"""
