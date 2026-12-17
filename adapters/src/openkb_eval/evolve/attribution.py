"""四类归因（骨架）。

规划：把一次失败归到 retrieve / rank / answer / citation 四类，
每条归因必须附可复核的样本与判据；LLM 只辅助措辞，不参与判分。

状态：0.1.0 未实现。
"""
from __future__ import annotations


def classify(row: dict, *, judge: object | None = None) -> dict:
    """返回 `{cause, evidence, confidence}`。"""
    raise NotImplementedError("evolve.attribution.classify 尚未实现，见 ROADMAP.md")
