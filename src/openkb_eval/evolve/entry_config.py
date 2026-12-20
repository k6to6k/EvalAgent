"""三个演示入口共用的配置解析与预算口径（批次 8：CLI 对齐）。

为什么单独抽出来：``demo``（Mock 闭环）、``demo-real``（真规划）、
``demo-attribution-real``（真归因）此前各写一套「读配置 → 拼 LLM 连接参数 →
算预算上限」的逻辑。同一份 ``agent.yaml`` 在三个入口被解释成不同结果时，
排查代价极高：不是配置错，而是入口不一致。

本模块只做**解析**，不建客户端、不发请求、不装配阶段。约定（与
``core/agent_settings.py`` 一致）：

- 优先级：显式传参 > ``config/agent.yaml`` > 环境变量 > 内置默认；
- 调用上限三态：``None`` = 按触发级别默认，``0`` = 明确不限，``>0`` = 硬上限；
- 密钥只通过环境变量名（``llm.api_key_env``）读取，不落到任何返回值或日志。
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Mapping

from openkb_eval.agent_core.agent_settings import AgentSettings, load_agent_settings
from openkb_eval.agent_core.config import (
    ENV_API_KEY,
    EvalAgentLLMConfig,
    load_evalagent_llm_config,
)
from openkb_eval.agent_core.errors import ConfigError
from openkb_eval.agent_core.models import TriggerLevel
from openkb_eval.evolve.context import BudgetLedger

#: 未显式给 trigger-level 时统一按 T2（深度诊断）跑，与 Mock 入口默认一致。
DEFAULT_TRIGGER_LEVEL = TriggerLevel.T2


def resolve_trigger_level(raw: str | None) -> TriggerLevel:
    """把 CLI 字符串转成触发级别；非法值给出可读错误而不是 ``ValueError`` 栈。"""
    if raw is None:
        return DEFAULT_TRIGGER_LEVEL
    value = str(raw).strip().upper()
    try:
        return TriggerLevel(value)
    except ValueError:
        allowed = "/".join(level.value for level in TriggerLevel)
        raise ConfigError(
            f"--trigger-level 只能是 {allowed}，当前 {raw!r}", error_code="CONFIG_INVALID"
        ) from None


def require_diagnostic_level(trigger_level: TriggerLevel, *, entry: str) -> None:
    """两个真实单阶段入口只做规划/归因，本就必须进入诊断闭环。

    T0 按 §1.3.1 不启动诊断闭环，让它在真实入口跑一遍再被预算闸门拦下，
    会把「级别本就不该跑」误记成 BUDGET_EXCEEDED。这里提前拒绝并指明正确入口。
    """
    if trigger_level is TriggerLevel.T0:
        raise ConfigError(
            f"{entry} 只跑规划/归因，T0 不启动诊断闭环；"
            "如需验证 T0，请用 demo --trigger-level T0",
            error_code="LEVEL_NOT_SUPPORTED",
        )


def load_settings(config_path: str | None) -> AgentSettings:
    """统一读取配置入口，供三个演示命令复用。"""
    return load_agent_settings(config_path)


def build_llm_config(settings: AgentSettings, *, env: Mapping[str, str] | None = None) -> EvalAgentLLMConfig:
    """按单文件配置拼出真实 LLM 连接参数。

    - 连接项：文件里写了就以文件为准，未写则沿用环境变量（``load_evalagent_llm_config``
      的 override 语义正是「override 优先」）；
    - 输出上限：``max_output_tokens=0`` 表示请求体不带该键，故无条件从配置透传；
    - 密钥：按 ``llm.api_key_env`` 指定的变量名读取（默认 ``OPENKB_EVALAGENT_LLM_API_KEY``），
      本函数只把取到的值放进内存配置对象，不写日志、不写文件、不返回明文。
    """
    source: Mapping[str, str] = os.environ if env is None else env
    # 配置允许自定义 Key 的变量名；这里按该名字实际取值并转成标准变量名注入，
    # 否则 ``api_key_env`` 只是被校验、从未生效——改配置也换不了 Key。
    key_env_name = settings.llm.api_key_env or ENV_API_KEY
    key_value = source.get(key_env_name, "").strip()
    config = load_evalagent_llm_config(
        env=source,
        override={
            name: value
            for name, value in {
                "OPENKB_EVALAGENT_LLM_BASE_URL": settings.llm.base_url,
                "OPENKB_EVALAGENT_LLM_MODEL": settings.llm.model,
                "OPENKB_EVALAGENT_LLM_TIMEOUT_S": str(settings.llm.timeout_s),
                "OPENKB_EVALAGENT_LLM_MAX_RETRIES": str(settings.llm.max_retries),
                # 空串不下发，避免把环境里同名的空值当成「已配置」。
                ENV_API_KEY: key_value,
            }.items()
            if value
        },
    )
    if not config.is_complete:
        missing = ", ".join(config.missing_env)
        hint = f"（当前 llm.api_key_env={key_env_name}）"
        raise ConfigError(
            f"EvalAgent 诊断模型配置缺失: {missing}{hint}；"
            "请在 .env 或 config/agent.yaml 中填写",
            error_code="EVALAGENT_LLM_CONFIG_MISSING",
        )
    return replace(
        config,
        max_output_tokens=settings.llm.max_output_tokens,
        output_token_field=settings.llm.output_token_field,
    )


def resolve_call_limit(
    settings: AgentSettings, trigger_level: TriggerLevel, explicit: int | None
) -> int:
    """按「显式传参 > 配置 > 触发级别默认」求本循环调用上限。

    T0 恒为 0（零评测侧 LLM）：调用方须把 0 解释成「禁止调用」，不能当成「不限」。
    """
    if trigger_level is TriggerLevel.T0:
        return 0
    if explicit is not None:
        if explicit < 0:
            raise ConfigError("--llm-call-limit 不得为负", error_code="CONFIG_INVALID")
        return explicit
    return settings.resolve_call_limit(trigger_level.value)


def build_budget(
    settings: AgentSettings,
    trigger_level: TriggerLevel,
    explicit_call_limit: int | None = None,
) -> BudgetLedger:
    """按统一口径构造预算账本：次数硬上限 + token 软预算 + 计划校验重试上限。

    ``zero_llm`` 只对 T0 打开：T0 不允许任何评测侧 LLM 调用，用闸门拦截而不是靠
    ``llm_call_limit=0``（在次数三态里 0 表示「不限」）。
    """
    limit = resolve_call_limit(settings, trigger_level, explicit_call_limit)
    return BudgetLedger(
        llm_call_limit=limit,
        token_budget=settings.budget.token_budget,
        warn_ratio=settings.budget.warn_ratio,
        plan_validation_limit=settings.budget.plan_validation_limit,
        zero_llm=trigger_level is TriggerLevel.T0,
    )


__all__ = [
    "DEFAULT_TRIGGER_LEVEL",
    "build_budget",
    "build_llm_config",
    "load_settings",
    "require_diagnostic_level",
    "resolve_call_limit",
    "resolve_trigger_level",
]
