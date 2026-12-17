"""L1-03 query 无引用可识别：refusal=false 且 citations 为空可被报告标注。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-03")
def test_l1_03_query_empty_citations() -> None:
    """query 无引用可识别：refusal=false 且 citations 为空可被报告标注。"""
