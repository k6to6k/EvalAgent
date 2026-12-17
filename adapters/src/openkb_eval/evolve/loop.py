"""EvalAgent 进化闭环（骨架）。

规划：失败样本 → 归因 → 生成改进建议（提示词 / 切块 / 检索参数）→ 人在回路审批
→ 回归验证 → 留痕。任何一步不可回滚就不执行。

状态：0.1.0 未实现。
"""
from __future__ import annotations


def run_loop(run: dict, *, approver: object | None = None) -> dict:
    """推进五阶段状态机；`approver` 为 None 时只产出建议，不落任何改动。"""
    raise NotImplementedError("evolve.loop.run_loop 尚未实现，见 ROADMAP.md")


def rollback(change_id: str) -> dict:
    raise NotImplementedError("evolve.loop.rollback 尚未实现，见 ROADMAP.md")
