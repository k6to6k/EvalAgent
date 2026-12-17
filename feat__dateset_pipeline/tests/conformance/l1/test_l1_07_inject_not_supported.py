"""L1-07 未实现探针返回 1004：inject 默认抛 NOT_SUPPORTED 而非伪造成功。

用例细节以 docs/OpenKB-Eval适配器协议规范.md §6.1 为准；M2 里程碑实现。
"""

from __future__ import annotations

import pytest


@pytest.mark.skip(reason="M2: 待实现 conformance 用例 L1-07")
def test_l1_07_inject_not_supported() -> None:
    """未实现探针返回 1004：inject 默认抛 NOT_SUPPORTED 而非伪造成功。"""
