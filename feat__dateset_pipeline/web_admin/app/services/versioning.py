"""版本发布三校验与版本号规则（对齐《接口设计说明书》§7.8）。

校验：
- track=PUBLIC 且 change_type 含换血 → 2031 官方轨不可变更
- 换血比例 > 20%（月度上限）→ 2033
- major 变更缺双审批 → 2034

版本号规则：只换血/扩容 → minor；动 gold/答案 → major；纯勘误 → patch。
"""
from __future__ import annotations

from app.errors import (
    ERR_MAJOR_NEEDS_DOUBLE_APPROVAL,
    ERR_PUBLIC_TRACK_LOCKED,
    ERR_SWAP_RATIO_EXCEEDED,
    err,
)


def next_version(current: str, change_type: str) -> str:
    """按语义化版本 + 变更类型推导下一个版本号。"""
    try:
        major, minor, patch = (int(p) for p in current.lstrip("v").split("."))
    except ValueError:
        return "v1.0.0"
    if change_type == "major":
        return f"v{major + 1}.0.0"
    if change_type == "minor":
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


def validate_release(
    *,
    track: str,
    change_type: str,
    swap_ratio: float,
    swap_ratio_cap: float,
    has_double_approval: bool,
) -> None:
    """发布新版本的三道强制校验，任一不满足抛 BizError。"""
    # 2031：官方轨固定不动，含换血即拒绝
    if track == "PUBLIC" and change_type in {"minor", "major"}:
        raise err(ERR_PUBLIC_TRACK_LOCKED, "官方轨固定不动 · 变更需发新版本")
    # 2033：换血比例超限
    if swap_ratio > swap_ratio_cap:
        raise err(
            ERR_SWAP_RATIO_EXCEEDED,
            f"换血比例 {swap_ratio:.1%} 超过月度上限 {swap_ratio_cap:.0%}",
        )
    # 2034：major 变更需双审批
    if change_type == "major" and not has_double_approval:
        raise err(ERR_MAJOR_NEEDS_DOUBLE_APPROVAL)
