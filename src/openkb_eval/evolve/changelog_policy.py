"""变更日志进入诊断链路的策略（DECIDED-07 第 2 项）。

三种模式（配置 ``perception.changelog_mode``）：

| 模式 | 行为 |
| --- | --- |
| ``off`` | 完全不读变更日志；归因侧拿到空背景 |
| ``context_only`` | 读取，仅作归因背景，不用它建单（默认） |
| ``alerting`` | 允许仅凭变更日志建单（需授权） |

当前实现边界：``alerting`` 所需的「由变更日志建单」链路尚未接入。按「不静默降级」
原则，配成 ``alerting`` 会在启动期直接报错，而不是悄悄按 ``context_only`` 跑——
否则运维以为告警式建单已开启，实际一条都不会建。

另一条同样来自裁决的口径：**读失败记 N/A，不记「无变更」**。把读取失败伪装成
「确实没有变更」会导致归因把「没查到」当成「没发生」，从而排除掉真实根因。
"""

from __future__ import annotations

from openkb_eval.agent_core.errors import ConfigError

MODE_OFF = "off"
MODE_CONTEXT_ONLY = "context_only"
MODE_ALERTING = "alerting"

VALID_MODES: tuple[str, ...] = (MODE_OFF, MODE_CONTEXT_ONLY, MODE_ALERTING)

#: 读取失败的显式标记：与「无变更」区分，避免归因把未读到当成没发生。
CHANGELOG_READ_FAILED_SUMMARY = "变更日志读取失败（N/A），不代表无变更"


def normalize_mode(mode: str | None) -> str:
    value = (mode or MODE_CONTEXT_ONLY).strip()
    if value not in VALID_MODES:
        raise ConfigError(
            f"perception.changelog_mode 只能是 {' / '.join(VALID_MODES)}，当前 {value!r}",
            error_code="CONFIG_INVALID",
        )
    return value


def assert_supported(mode: str | None) -> None:
    """启动期校验：拒绝尚未实现的 alerting，避免静默降级。"""
    value = normalize_mode(mode)
    if value == MODE_ALERTING:
        raise ConfigError(
            "perception.changelog_mode=alerting 需要的「仅凭变更日志建单」链路尚未接入；"
            "请先使用 context_only（读取但不建单）或 off（不读取）",
            error_code="CHANGELOG_MODE_UNSUPPORTED",
        )


def summary_for_attribution(
    mode: str | None, raw_summary: str, *, read_failed: bool = False
) -> str:
    """按模式裁剪交给归因阶段的变更日志背景。

    ``off`` 时不把任何内容交给归因；``context_only`` 原样透传。``alerting`` 在
    启动期已被 ``assert_supported`` 拒绝，这里亦不再接受。

    ``read_failed=True`` 时**不返回空串**，而是返回显式的 N/A 标记：按裁决口径，
    「读取失败」与「确实没有变更」必须可区分，否则归因会把「没查到」当成「没发生」。
    """
    value = normalize_mode(mode)
    if value == MODE_ALERTING:
        raise ConfigError(
            "perception.changelog_mode=alerting 尚未接入", error_code="CHANGELOG_MODE_UNSUPPORTED"
        )
    if value == MODE_OFF:
        return ""
    if read_failed:
        return CHANGELOG_READ_FAILED_SUMMARY
    return raw_summary or ""


__all__ = [
    "MODE_ALERTING",
    "MODE_CONTEXT_ONLY",
    "MODE_OFF",
    "VALID_MODES",
    "assert_supported",
    "normalize_mode",
    "summary_for_attribution",
]
