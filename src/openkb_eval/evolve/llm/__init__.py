"""LLM 客户端层：协议 + Mock 实现 + OpenAI 兼容真实实现。

注意：本包默认**不触发任何网络请求**；``OpenAICompatClient`` 只有被显式实例化并调用
``complete()`` 时才会访问模型服务。
"""

from __future__ import annotations

from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest, LLMResponse
from openkb_eval.evolve.llm.mock_client import (
    TASK_ATTRIBUTE_INCIDENT,
    TASK_PLAN_RECIPE,
    MockLLMClient,
)
from openkb_eval.evolve.llm.openai_compat import (
    LLMCallFailed,
    LLMResponseInvalid,
    OpenAICompatClient,
)

__all__ = [
    "LLMCallFailed",
    "LLMClient",
    "LLMMessage",
    "LLMRequest",
    "LLMResponse",
    "LLMResponseInvalid",
    "MockLLMClient",
    "OpenAICompatClient",
    "TASK_ATTRIBUTE_INCIDENT",
    "TASK_PLAN_RECIPE",
]
