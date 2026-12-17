"""护栏：人在回路、可回滚、留痕（骨架）。

状态：0.1.0 未实现。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Change:
    """一次待执行的改动。`reversible=False` 时必须人工二次确认。"""

    change_id: str
    summary: str
    reversible: bool = True


def require_approval(change: Change, approver: object | None) -> bool:
    raise NotImplementedError("evolve.guardrail.require_approval 尚未实现，见 ROADMAP.md")


def audit_log(change: Change, decision: bool, reason: str) -> dict:
    raise NotImplementedError("evolve.guardrail.audit_log 尚未实现，见 ROADMAP.md")
