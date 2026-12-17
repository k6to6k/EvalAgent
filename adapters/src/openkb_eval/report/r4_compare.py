"""R4 跨系统对比报告（骨架）。

规划：同一数据集、同一 K 下对齐多个系统的指标与区间，
只做“同语料可比”的对比；语料指纹不同直接拒绝，不出并排表。

状态：0.1.0 未实现。
"""
from __future__ import annotations


def align(reports: list[dict]) -> dict:
    """校验数据集与 k 一致后，转成 `{metric_id: {system: value}}`。"""
    raise NotImplementedError("report.r4_compare.align 尚未实现，见 ROADMAP.md")


def render_markdown(aligned: dict) -> str:
    raise NotImplementedError("report.r4_compare.render_markdown 尚未实现，见 ROADMAP.md")
