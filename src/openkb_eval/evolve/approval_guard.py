"""审批人名单与角色互异校验（DECIDED-07 第 7 项 → 已按风险分级修正）。

依据：负责人裁决与甲方权威文档（REQ v1.9 / PRD §3 / 数据库 v1.3 §5.24）——
**高风险变更两人独立批准方生效，中风险单人、低风险自动放行**；审批记录含审批人
姓名、角色、时间、驳回理由。会签人数由 ``risk_policy`` 按风险分级判定，本模块只做
「名单 + 角色互异」校验，不再硬编码双签。

职责边界：
- 本模块只做**名单与策略**：谁能审、角色是否互异、启动时名单是否足以支撑高风险双签；
- 提案状态流转与会签人数由 ``ProposalLifecycleService``（接入 ``risk_policy``）负责，
  本模块不写库。

启动即校验的原因：审批人不足会让高风险提案永久卡在待审批，越早暴露越好；
但不能在校验不过时阻止「只跑一次 Mock 诊断」——因此校验挂在**启用提案持久化**
的装配点（见 ``demo.run_demo`` 的 ``run_db`` 分支）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from openkb_eval.agent_core.agent_settings import Approver, validate_approvers
from openkb_eval.agent_core.errors import ConfigError

#: 高风险双签所需的最少审批人数（启动校验用）；会签人数本身由 risk_policy 分级。
REQUIRED_SIGNATURES = 2


@dataclass(frozen=True)
class ApprovalRoster:
    """已校验的审批人名单；``role_of`` 可直接作为生命周期服务的授权回调。"""

    approvers: tuple[Approver, ...]

    @classmethod
    def from_settings(cls, settings: Any) -> "ApprovalRoster":
        evolution = getattr(settings, "evolution", None)
        approvers = tuple(getattr(evolution, "approvers", ()) or ())
        roster = cls(approvers=approvers)
        roster.validate()
        return roster

    def validate(self) -> None:
        if len(self.approvers) < REQUIRED_SIGNATURES:
            raise ConfigError(
                f"evolution.approval.approvers 至少需要 {REQUIRED_SIGNATURES} 人（双人会签）；"
                f"当前 {len(self.approvers)} 人。请在 config/agent.yaml 的 evolution.approval 段配置",
                error_code="APPROVAL_ROSTER_INSUFFICIENT",
            )
        roles = {item.role for item in self.approvers}
        if len(roles) < REQUIRED_SIGNATURES:
            raise ConfigError(
                "evolution.approval.approvers 的角色必须互异（双人会签要求两人角色不同）",
                error_code="APPROVAL_ROLE_NOT_DISTINCT",
            )
        names = [item.name for item in self.approvers]
        if len(names) != len(set(names)):
            raise ConfigError(
                "evolution.approval.approvers 含重复审批人", error_code="APPROVAL_DUPLICATE"
            )

    def role_of(self, actor_id: str, _submission: Any = None) -> str | None:
        """仅在名单内返回角色；名单外一律视为无审批权限。"""
        for item in self.approvers:
            if item.name == actor_id:
                return item.role
        return None

    def is_approver(self, actor_id: str) -> bool:
        return self.role_of(actor_id) is not None

    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.approvers)

    def roles(self) -> tuple[str, ...]:
        return tuple(item.role for item in self.approvers)


def build_approval_role(settings: Any):
    """构造生命周期服务所需的 ``approval_role`` 回调；名单非法时抛 ``ConfigError``。"""
    roster = ApprovalRoster.from_settings(settings)
    return roster.role_of


def validate_for_startup(settings: Any) -> None:
    """启动阶段校验；与 ``agent_settings.validate_approvers`` 同口径，但错误码更具体。"""
    ApprovalRoster.from_settings(settings)


def approver_names(settings: Any) -> Iterable[str]:
    return ApprovalRoster.from_settings(settings).names()


__all__ = [
    "REQUIRED_SIGNATURES",
    "ApprovalRoster",
    "approver_names",
    "build_approval_role",
    "validate_for_startup",
    "validate_approvers",
]
