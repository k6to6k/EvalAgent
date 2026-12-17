"""LLM 客户端层：协议 + Mock 实现。真实客户端在后续阶段接入。"""

from __future__ import annotations

from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest, LLMResponse
from openkb_eval.evolve.llm.mock_client import (
    TASK_ATTRIBUTE_INCIDENT,
    TASK_PLAN_RECIPE,
    MockLLMClient,
)

__all__ = [
    "LLMClient",
    "LLMMessage",
    "LLMRequest",
    "LLMResponse",
    "MockLLMClient",
    "TASK_ATTRIBUTE_INCIDENT",
    "TASK_PLAN_RECIPE",
]
