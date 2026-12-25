"""R3 分卷报告（骨架）。

规划：按同域 / 跨域 / 多跳 / 拒答 / 安全等切片拆指标，
每卷给样本量、点估计、区间，样本不足的卷只披露不出灯。

状态：0.1.0 未实现。
"""
from __future__ import annotations


def build_slices(rows: list[dict]) -> dict[str, list[dict]]:
    """按 `domain` / `hops` / `answerable` 切卷。"""
    raise NotImplementedError("report.r3_slices.build_slices 尚未实现，见 ROADMAP.md")


def summarize(slices: dict[str, list[dict]]) -> dict:
    raise NotImplementedError("report.r3_slices.summarize 尚未实现，见 ROADMAP.md")
