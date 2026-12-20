"""配置加载:环境变量 + 配置文件两级覆盖(EC-05),样例见 .env.example。

本模块只放**最小可用**的读取入口,不引入 `.env` 文件解析依赖:环境变量优先,
进程内可通过 ``override`` 注入配置文件值(测试用)。

现有配置段:

    EvalAgent 诊断模型(规划 / 归因)  OPENKB_EVALAGENT_LLM_*   ``load_evalagent_llm_config``
    LLM 裁判(指标执行链路)            OPENKB_JUDGE_*           不归本模块管,保持隔离

设计约束(ADR-0002 §5、v3.1 §7.10):诊断模型与裁判是两条职责线,配置段不得互相复用;
密钥只在内存中读取,**不得**写入日志、异常详情、``repr()`` 或运行记录。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from openkb_eval.agent_core.errors import ConfigError

#: 诊断模型配置项的环境变量名(前缀固定,便于与 ``OPENKB_JUDGE_*`` 区分)。
ENV_BASE_URL = "OPENKB_EVALAGENT_LLM_BASE_URL"
ENV_API_KEY = "OPENKB_EVALAGENT_LLM_API_KEY"
ENV_MODEL = "OPENKB_EVALAGENT_LLM_MODEL"
ENV_TIMEOUT_S = "OPENKB_EVALAGENT_LLM_TIMEOUT_S"
ENV_MAX_RETRIES = "OPENKB_EVALAGENT_LLM_MAX_RETRIES"
ENV_TOKEN_BUDGET = "OPENKB_EVALAGENT_LLM_TOKEN_BUDGET"

ENV_NAMES: tuple[str, ...] = (
    ENV_BASE_URL,
    ENV_API_KEY,
    ENV_MODEL,
    ENV_TIMEOUT_S,
    ENV_MAX_RETRIES,
    ENV_TOKEN_BUDGET,
)

#: 默认值(v3.1 / 本阶段需求:超时 60 秒,不主动重试)。
DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_RETRIES = 0
#: token 软预算默认值（成本软预警，不硬停）。0 = 不设预算、不预警。
#: 注意：这是暂定默认值，正式值应通过配置注入（环境变量 / 配置文件），不得在代码写死。
DEFAULT_TOKEN_BUDGET = 0


@dataclass(frozen=True)
class EvalAgentLLMConfig:
    """EvalAgent 诊断模型连接参数。

    自定义 ``__repr__`` 把 ``api_key`` 固定显示为 ``***``:任何日志、异常或调试输出回显
    整个对象时都不会带出密钥。完整性由 ``missing_env`` 表达;调用方在真正发请求前
    自行决定是否报错。
    """

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_retries: int = DEFAULT_MAX_RETRIES
    #: token 成本软预算（不硬停）；0 = 不设预算。可经配置注入，不写死。
    token_budget: int = DEFAULT_TOKEN_BUDGET
    #: 单次响应输出上限；0 = 请求体不携带该字段（不同模型对键名要求不同）。
    max_output_tokens: int = 0
    output_token_field: str = "max_tokens"

    def __repr__(self) -> str:  # pragma: no cover - 仅用于调试输出
        return (
            f"EvalAgentLLMConfig(base_url={self.base_url!r}, api_key='***', "
            f"model={self.model!r}, timeout_s={self.timeout_s!r}, "
            f"max_retries={self.max_retries!r}, token_budget={self.token_budget!r})"
        )

    @property
    def is_complete(self) -> bool:
        return not self.missing_env

    @property
    def missing_env(self) -> tuple[str, ...]:
        """真正发起请求所必需、但当前未提供(或为空)的环境变量名。"""
        required = {ENV_BASE_URL: self.base_url, ENV_API_KEY: self.api_key, ENV_MODEL: self.model}
        return tuple(name for name, value in required.items() if not value.strip())


def _parse_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(
            f"环境变量 {name} 必须是数字,当前值无法解析", error_code="CONFIG_INVALID"
        ) from exc
    if value <= 0:
        raise ConfigError(f"环境变量 {name} 必须大于 0", error_code="CONFIG_INVALID")
    return value


def _parse_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(
            f"环境变量 {name} 必须是整数,当前值无法解析", error_code="CONFIG_INVALID"
        ) from exc
    if value < 0:
        raise ConfigError(f"环境变量 {name} 不得为负", error_code="CONFIG_INVALID")
    return value


def load_evalagent_llm_config(
    env: Mapping[str, str] | None = None,
    *,
    override: Mapping[str, str] | None = None,
) -> EvalAgentLLMConfig:
    """读取 EvalAgent 诊断模型配置。

    :param env: 环境变量映射,默认取 ``os.environ``(测试可注入)。
    :param override: 配置文件等更高优先级来源的值,按变量名覆盖环境变量(EC-05「配置文件 » 环境变量」的
        例外:本模块约定 **override 优先**,供调用方显式指定)。
    :raises ConfigError: 数值型配置格式非法。
    """
    source: dict[str, str] = dict(os.environ if env is None else env)
    if override:
        for name, value in override.items():
            if name in ENV_NAMES and value is not None:
                source[name] = str(value)

    return EvalAgentLLMConfig(
        base_url=source.get(ENV_BASE_URL, "").strip(),
        api_key=source.get(ENV_API_KEY, "").strip(),
        model=source.get(ENV_MODEL, "").strip(),
        timeout_s=_parse_float(source, ENV_TIMEOUT_S, DEFAULT_TIMEOUT_S),
        max_retries=_parse_int(source, ENV_MAX_RETRIES, DEFAULT_MAX_RETRIES),
        token_budget=_parse_int(source, ENV_TOKEN_BUDGET, DEFAULT_TOKEN_BUDGET),
    )


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_TOKEN_BUDGET",
    "ENV_API_KEY",
    "ENV_BASE_URL",
    "ENV_MAX_RETRIES",
    "ENV_MODEL",
    "ENV_NAMES",
    "ENV_TIMEOUT_S",
    "ENV_TOKEN_BUDGET",
    "EvalAgentLLMConfig",
    "load_evalagent_llm_config",
]
