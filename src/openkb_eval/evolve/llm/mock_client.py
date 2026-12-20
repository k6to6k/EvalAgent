"""Mock LLM 客户端：不联网、不计入真实模型调用。

关键约束（v3.0 P.4 + 用户本轮要求）：

- Mock 输出带 ``is_mock=True``，运行记录与最终输出必须能看出结果来自模拟；
- ``budget.consume_llm_call`` 仍被调用，以便验证「预算计数入口」生效；
  因此 Mock 运行结束时 ``total_cost.llm_calls`` 是**模拟调用次数**，
  与「真实模型调用 0 次」不矛盾 —— 后者由 ``mock_boundary.llm=True`` 表达，
  并由 ``tests`` 断言「不存在任何真实 HTTP 客户端」。

接入真实模型时新增 ``OpenAICompatClient`` 实现同一 ``LLMClient`` 协议即可，五阶段代码不变。
"""

from __future__ import annotations

import copy
from typing import Any

from openkb_eval.agent_core.errors import LLMOutputInvalid
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse

TASK_PLAN_RECIPE = "plan_recipe"
TASK_ATTRIBUTE_INCIDENT = "attribute_incident"


class MockLLMClient:
    """按 ``LLMRequest.task`` 返回预置结构化输出。

    预置输出由测试 / Demo 通过 ``responses`` 注入，客户端本身不含任何业务判断，
    避免把「Mock 的答案」伪装成「模型的推理」。
    """

    model_name = "mock-llm"

    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self._responses = copy.deepcopy(responses)
        self.call_log: list[str] = []

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        # 记账位置刻意与真实客户端一致：发起调用前先扣预算（v3.0 §8.4.4）
        budget.consume_llm_call()
        self.call_log.append(request.task)

        payload = self._responses.get(request.task)
        if payload is None:
            raise LLMOutputInvalid(
                f"Mock LLM 未预置 task={request.task} 的输出",
                error_code="MOCK_RESPONSE_MISSING",
                detail={"task": request.task},
            )
        # Mock 无真实 token 用量：仍调用回填入口以保持与真实客户端一致的记账路径
        # （tokens 均为 0，不会触发软预警）。
        budget.record_tokens(tokens_in=0, tokens_out=0)
        return LLMResponse(
            raw=copy.deepcopy(payload),
            model=self.model_name,
            tokens_in=0,
            tokens_out=0,
        )


__all__ = ["MockLLMClient", "TASK_ATTRIBUTE_INCIDENT", "TASK_PLAN_RECIPE"]
