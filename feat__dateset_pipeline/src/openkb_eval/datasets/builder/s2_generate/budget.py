"""H03 调用前上下文预算检查（最小实现，需求 84736，方案见对接记录第八节）。

设计要点：
- **估算模式 only**：`estimate_pass` 仅表示按字符比率估算通过，**不构成安全
  保证**；`exact_pass`（精确 tokenizer 计数）**未实现**——只有 tokenizer、消息
  模板及计数范围与服务端匹配时才允许启用，当前代码不含该路径；
- **无默认值编造**：context_window / max_output_tokens / request_max_tokens /
  chars_per_token / margin 全部来自显式环境配置，缺失即视为"未配置"，
  绝不静默取一个看似合理的默认；
- **配置缺失 → 真实调用默认阻止**（记 BUDGET_CONFIG_MISSING）；
  受控例外须显式 `OPENKB_S2_LLM_ALLOW_NO_BUDGET=1`（默认关闭，
  **变量存在≠调用授权**，仍须走既有授权口径），例外使用会在运行记录留痕；
- **超限 → CONTEXT_TOO_LONG 阻断**：发生在完整请求渲染后、Provider 调用前，
  不截断证据、不调用 Provider、不消耗请求额度，失败记录携带预算明细；
- **输出上限参数显式配置**：`OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM` 仅接受
  `max_tokens` / `max_completion_tokens`（openai SDK 已实现的两个选项），
  不自动向网关试探；请求发送值与预算预留值来自同一配置（同一
  request_max_tokens），杜绝不一致。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

#: 输出上限参数名白名单（仅本地 SDK 已实现选项；网关接受性未验证）
OUTPUT_LIMIT_PARAMS = frozenset({"max_tokens", "max_completion_tokens"})

ENV_CONTEXT_WINDOW = "OPENKB_S2_LLM_CONTEXT_WINDOW"
ENV_MAX_OUTPUT_TOKENS = "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS"
ENV_REQUEST_MAX_TOKENS = "OPENKB_S2_LLM_REQUEST_MAX_TOKENS"
ENV_CHARS_PER_TOKEN = "OPENKB_S2_LLM_CHARS_PER_TOKEN"
ENV_BUDGET_MARGIN_RATIO = "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO"
ENV_OUTPUT_LIMIT_PARAM = "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM"
ENV_ALLOW_NO_BUDGET = "OPENKB_S2_LLM_ALLOW_NO_BUDGET"  # 受控例外，默认关闭


class BudgetErrorCode(str, Enum):
    CONTEXT_TOO_LONG = "CONTEXT_TOO_LONG"
    BUDGET_CONFIG_MISSING = "BUDGET_CONFIG_MISSING"
    BUDGET_CONFIG_INVALID = "BUDGET_CONFIG_INVALID"


@dataclass
class BudgetConfig:
    """显式解析后的预算配置；任一项缺失时 config 为 None（不编造默认）。"""

    context_window: int
    max_output_tokens: int
    request_max_tokens: int
    chars_per_token: float
    margin_ratio: float
    output_limit_param: str

    def validate(self) -> list[str]:
        """返回非法项说明（空列表=合法）；启动即校验，不静默取默认。"""
        errors: list[str] = []
        if self.context_window <= 0:
            errors.append(f"{ENV_CONTEXT_WINDOW} 必须为正整数")
        if self.max_output_tokens <= 0:
            errors.append(f"{ENV_MAX_OUTPUT_TOKENS} 必须为正整数")
        if self.request_max_tokens <= 0:
            errors.append(f"{ENV_REQUEST_MAX_TOKENS} 必须为正整数")
        if self.chars_per_token <= 0:
            errors.append(f"{ENV_CHARS_PER_TOKEN} 必须为正数")
        if not 0 <= self.margin_ratio < 1:
            errors.append(f"{ENV_BUDGET_MARGIN_RATIO} 必须在 [0,1) 内")
        if self.output_limit_param not in OUTPUT_LIMIT_PARAMS:
            errors.append(f"{ENV_OUTPUT_LIMIT_PARAM} 仅支持 {sorted(OUTPUT_LIMIT_PARAMS)}")
        if self.request_max_tokens > self.max_output_tokens:
            errors.append(f"{ENV_REQUEST_MAX_TOKENS} 不得超过 {ENV_MAX_OUTPUT_TOKENS}")
        if self.max_output_tokens > self.context_window:
            errors.append(f"{ENV_MAX_OUTPUT_TOKENS} 不得超过 {ENV_CONTEXT_WINDOW}")
        return errors


def load_budget_config() -> tuple[BudgetConfig | None, list[str], bool]:
    """从环境读取预算配置。

    返回 (config, missing_fields, allow_no_budget)：
    - 全部必填项齐全且合法 → config 有效；
    - 任一缺失 → config=None + missing 清单（真实调用默认阻止）；
    - 非法（存在但取值错误）→ 抛 ProviderNotConfigured（启动即报，不取默认）；
    - allow_no_budget 仅在显式 =="1" 时为 True（默认关闭；变量存在≠授权）。
    """
    from openkb_eval.datasets.builder.s2_generate.config import getenv as profile_getenv
    from openkb_eval.datasets.builder.s2_generate.provider import ProviderNotConfigured

    required = {
        ENV_CONTEXT_WINDOW: int,
        ENV_MAX_OUTPUT_TOKENS: int,
        ENV_REQUEST_MAX_TOKENS: int,
        ENV_CHARS_PER_TOKEN: float,
        ENV_BUDGET_MARGIN_RATIO: float,
        ENV_OUTPUT_LIMIT_PARAM: str,
    }
    # 预算变量按当前激活 profile 解析（需求 85816）：profile 模式下不继承
    # 扁平变量——换模型不得静默沿用其它模型的长度限制。
    values = {name: profile_getenv(name) for name in required}
    # 缺项按当前口径报变量名（profile 模式下展示 profile 变量名，报错可执行）
    from openkb_eval.datasets.builder.s2_generate.config import profile_var

    missing = [profile_var(name) for name, value in values.items() if not value]
    allow_no_budget = profile_getenv(ENV_ALLOW_NO_BUDGET) == "1"
    if missing:
        return None, missing, allow_no_budget
    try:
        config = BudgetConfig(
            context_window=int(values[ENV_CONTEXT_WINDOW]),
            max_output_tokens=int(values[ENV_MAX_OUTPUT_TOKENS]),
            request_max_tokens=int(values[ENV_REQUEST_MAX_TOKENS]),
            chars_per_token=float(values[ENV_CHARS_PER_TOKEN]),
            margin_ratio=float(values[ENV_BUDGET_MARGIN_RATIO]),
            output_limit_param=values[ENV_OUTPUT_LIMIT_PARAM],
        )
    except ValueError as exc:
        raise ProviderNotConfigured(f"预算配置取值非法：{exc}") from exc
    errors = config.validate()
    if errors:
        raise ProviderNotConfigured("预算配置非法：" + "；".join(errors))
    return config, [], allow_no_budget


@dataclass
class BudgetDecision:
    """一次预算检查的判定与明细（供失败记录与运行留痕使用）。"""

    mode: str  # estimate（估算模式；exact 未实现）
    verdict: str  # estimate_pass / blocked_context_too_long / blocked_config_missing
    est_input_tokens: int | None
    budget_total: int | None  # est_input + request_max_tokens + margin
    context_window: int | None
    request_max_tokens: int | None
    margin_tokens: int | None
    chars_per_token: float | None
    missing_fields: list[str] | None = None
    no_budget_exception_used: bool = False  # 例外使用留痕

    @property
    def passed(self) -> bool:
        return self.verdict == "estimate_pass"


def check_budget(prompt: str, config: BudgetConfig | None, missing: list[str]) -> BudgetDecision:
    """对**渲染后的完整请求文本**做估算预算检查（Provider 调用前调用）。

    - config 有效：预算 = est_input + request_max_tokens + margin×est_input；
      超出 context_window → blocked_context_too_long（不截断、不调用、不耗额度）；
    - config 缺失：blocked_config_missing（缺哪些字段写入 missing_fields）；
    - verdict 仅 estimate_pass（估算通过），**不宣称安全保证**；exact 模式未实现。
    """
    if config is None:
        return BudgetDecision(
            mode="estimate",
            verdict="blocked_config_missing",
            est_input_tokens=None,
            budget_total=None,
            context_window=None,
            request_max_tokens=None,
            margin_tokens=None,
            chars_per_token=None,
            missing_fields=list(missing),
        )
    est_input = len(prompt) / config.chars_per_token
    # 向上取整（需求 88715 修正）：历史实现 int(x)+1 对整除值多加 1
    # （100/2.0=50 → 51），且零余量也 +1（0 → 1），与文档声明的 ceil 公式
    # 不一致；2dd2e9b 基准同此（历史行为见提交说明，旧源码与历史日志不改）。
    est_input_tokens = math.ceil(est_input)
    margin_tokens = math.ceil(est_input * config.margin_ratio)
    budget_total = est_input_tokens + config.request_max_tokens + margin_tokens
    if budget_total > config.context_window:
        return BudgetDecision(
            mode="estimate",
            verdict="blocked_context_too_long",
            est_input_tokens=est_input_tokens,
            budget_total=budget_total,
            context_window=config.context_window,
            request_max_tokens=config.request_max_tokens,
            margin_tokens=margin_tokens,
            chars_per_token=config.chars_per_token,
        )
    return BudgetDecision(
        mode="estimate",
        verdict="estimate_pass",
        est_input_tokens=est_input_tokens,
        budget_total=budget_total,
        context_window=config.context_window,
        request_max_tokens=config.request_max_tokens,
        margin_tokens=margin_tokens,
        chars_per_token=config.chars_per_token,
    )


def margin_tokens_for(est_input_tokens: int, ratio: float = 0.05) -> int:
    """预算余量统一入口（98807-②）：ceil 口径 + 下限 1。

    消除 round/ceil 双口径：规划（ceil）与运行时前瞻/预留此前分别用
    ceil 与 round（如 margin 相差 1 导致 152,274 vs 152,276 两套账面）。
    本函数为唯一口径来源——pack_runner/qad5_gen 的余量一律经由本入口，
    与 check_budget 的 ceil 公式（88715 修正）一致，不再维护两套公式。
    """
    return max(1, math.ceil(est_input_tokens * ratio))


def budget_detail_message(decision: BudgetDecision) -> str:
    """失败记录中的预算明细（明确、可核对）。"""
    if decision.verdict == "blocked_config_missing":
        return (
            "预算配置缺失，真实调用默认阻止（受控例外须显式 "
            f"{ENV_ALLOW_NO_BUDGET}=1 且运行留痕）：缺少 {decision.missing_fields}"
        )
    return (
        f"预算超限（估算模式 {decision.mode}，非安全保证）："
        f"est_input={decision.est_input_tokens} + request_max_tokens="
        f"{decision.request_max_tokens} + margin={decision.margin_tokens} = "
        f"{decision.budget_total} > context_window={decision.context_window}"
        f"（chars_per_token={decision.chars_per_token}，为可配置估算参数）"
    )


__all__ = [
    "BudgetConfig",
    "BudgetDecision",
    "BudgetErrorCode",
    "ENV_ALLOW_NO_BUDGET",
    "ENV_BUDGET_MARGIN_RATIO",
    "ENV_CHARS_PER_TOKEN",
    "ENV_CONTEXT_WINDOW",
    "ENV_MAX_OUTPUT_TOKENS",
    "ENV_OUTPUT_LIMIT_PARAM",
    "ENV_REQUEST_MAX_TOKENS",
    "OUTPUT_LIMIT_PARAMS",
    "budget_detail_message",
    "check_budget",
    "load_budget_config",
    "margin_tokens_for",
]
