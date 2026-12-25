"""防泄漏隔离（骨架）。

规划：评测集与提示词、参考答案在跑分前做哈希比对，
确认被测系统没有把评测集内容写进自己的语料/缓存；命中即中止本次运行。

状态：0.1.0 未实现；当前只用 `datasets/validator.py` 的 sha256 校验防止语料被改。
"""
from __future__ import annotations

from pathlib import Path


def corpus_hashes(root: str | Path) -> dict[str, str]:
    """对目录下所有语料文件做 sha256，返回 `相对路径 -> 摘要`。"""
    raise NotImplementedError("engine.isolation.corpus_hashes 尚未实现，见 ROADMAP.md")


def check_isolation(dataset_dir: str | Path, sut_fingerprint: dict[str, str]) -> list[str]:
    """返回疑似泄漏的条目；空列表表示通过。"""
    raise NotImplementedError("engine.isolation.check_isolation 尚未实现，见 ROADMAP.md")
