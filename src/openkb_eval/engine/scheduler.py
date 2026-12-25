"""T0–T3 触发调度（骨架）。

规划：T0 提交前冒烟、T1 每日回归、T2 周度全量、T3 发版前审计。
调度器只负责“什么时候跑哪套数据集”，不负责跑（跑由 `engine/runner.py` 做）。

状态：0.1.0 未实现。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Trigger:
    """一次触发：级别、数据集、标签。"""

    level: str          # T0 / T1 / T2 / T3
    dataset: str
    label: str = ""


def plan(triggers: list[Trigger]) -> list[Trigger]:
    """按级别与依赖排序，返回本次要执行的触发列表。"""
    raise NotImplementedError("engine.scheduler.plan 尚未实现，见 ROADMAP.md")


def due(now: str, last_run: dict[str, str]) -> list[Trigger]:
    """根据上次运行时间判断哪些触发到期。"""
    raise NotImplementedError("engine.scheduler.due 尚未实现，见 ROADMAP.md")
