"""D1 baseline 自我重复去重的单测（采集侧 + 回填侧共用同一实现）。

问题背景：参照库对同一问题若返回同一段条款两次，拼接后答案成 ``A B A B``。
语义没错，但作为 baseline/gold 快照不干净。去重只在采集/回填当期生效，
不回溯改已入库数据。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COLLECT = REPO / "datasets/sec_d1/collect_baseline.py"


@pytest.fixture(scope="module")
def dedupe():
    spec = importlib.util.spec_from_file_location("collect_baseline_dedupe_test", COLLECT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.dedupe_repeated_answer


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("第十三条 不少于24学时。第十三条 不少于24学时。", "第十三条 不少于24学时。"),
        ("A。B。A。B。", "A。B。"),
        ("A。B。", "A。B。"),
        ("A。B。C。", "A。B。C。"),
        ("单句。", "单句。"),
        ("", ""),
        ("A。B。C。A。B。", "A。B。C。A。B。"),  # 非周期，不动
    ],
)
def test_dedupe(dedupe, answer, expected):
    assert dedupe(answer) == expected


def test_dedupe_keeps_meaning(dedupe):
    """去重后前半内容必须完整保留。"""
    first = "第十三条 岗前安全培训时间不得少于24学时。"
    out = dedupe(first + first)
    assert out == first
