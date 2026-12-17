"""pytest 全局夹具。

本文件只提供测试替身与最小 fixture，不包含业务断言。
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(scope="session")
def repo_root() -> Path:
    """仓库根目录。"""
    return ROOT


@pytest.fixture()
def frozen_clock() -> Iterator[str]:
    """固定时间戳字符串，供需要确定性时间输出的用例使用。"""
    yield "2026-10-26T00:00:00Z"
