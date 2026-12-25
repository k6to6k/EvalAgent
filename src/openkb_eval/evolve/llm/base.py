"""LLM 客户端协议。

依据：
- v3.0「运行机制图」§三：必须区分三层 ——
    LLM Client（只管通信与计数） / Parser+Validator（决定能否接受输出） / Executor（真正执行）。
  Client **不得**自行认定计划在业务上合法。
- v3.0 §七 第 4 节：模型输出用 JSON / 结构化格式承载，具体 SDK 字段「尚需在实际代码实现中确认」。
  因此本协议只用「Pydantic 模型 + 结构化字典」表达，不绑定任何厂商 SDK。
- 技术要求 §一.10：大模型通过 OpenAI 兼容接口调用，输出必须经 pydantic 校验；
  框架期**不接入真实接口**，只保留可替换的实现点。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from openkb_eval.evolve.context import BudgetLedger


@dataclass(frozen=True)
class LLMMessage:
    role: str
    content: str


@dataclass(frozen=True)
class LLMRequest:
    """一次 LLM 调用请求。

    ``task`` 标识用途（``plan_recipe`` / ``attribute_incident``），Mock 客户端按它返回预置输出；
    真实实现应据 ``task`` 选择提示词模板与输出 Schema。
    """

    task: str
    messages: tuple[LLMMessage, ...]
    schema_name: str
    context_summary: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMResponse:
    """原始响应。解析与校验由调用方（Parser/Validator）完成。"""

    raw: dict[str, Any]
    model: str
    tokens_in: int = 0
    tokens_out: int = 0


@runtime_checkable
class LLMClient(Protocol):
    """LLM 客户端协议。

    ``complete`` 必须在**实际发起调用**时经由 ``budget.consume_llm_call()`` 记账，
    以保证「一次真实 API 调用记一次」的口径（v3.0 §8.4.4）。
    """

    model_name: str

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse: ...


__all__ = ["LLMClient", "LLMMessage", "LLMRequest", "LLMResponse"]
