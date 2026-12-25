"""跨运行复用的 Mock 客户端：按「感知后真实事件」渲染预置输出。

为什么需要它：

- 事件存储命中历史业务键时，本轮感知沿用历史 ``Incident``（``incident_id`` 不再是新的
  ``INC-<本轮 run_id>``）；
- 而 ``Incident`` 在规划**之前**才由感知确定，计划必须引用这个真实标识，否则会被
  ``PlanValidator`` 的范围一致性检查拦下。

本模块只做「预置 JSON 的占位符替换」，不含任何业务推理：Mock 的答案仍由场景文件决定。
真实模型实现 ``LLMClient`` 协议即可替换本类。
"""

from __future__ import annotations

import copy
import json
from typing import Any

from openkb_eval.agent_core.errors import LLMOutputInvalid
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMClient, LLMRequest, LLMResponse
from openkb_eval.evolve.llm.mock_client import TASK_ATTRIBUTE_INCIDENT, TASK_PLAN_RECIPE

__all__ = ["MockPlanningClient", "render_mock_outputs"]


def _substitute(payload: Any, replacements: dict[str, str]) -> Any:
    """递归替换字符串中的占位符与完整等值字符串。"""
    if isinstance(payload, str):
        if payload in replacements:
            return replacements[payload]
        for placeholder, value in replacements.items():
            payload = payload.replace(placeholder, value)
        return payload
    if isinstance(payload, list):
        return [_substitute(item, replacements) for item in payload]
    if isinstance(payload, dict):
        return {key: _substitute(value, replacements) for key, value in payload.items()}
    return payload


def render_mock_outputs(
    scenario: dict[str, Any], *, run_id: str, incident_ref: str,
) -> dict[str, dict[str, Any]]:
    """把场景预置输出渲染成本轮实际可用的结果。

    ``{run_id}`` / ``INC-{run_id}`` 分别替换为本轮运行标识与感知阶段实际交接的事件标识。

    刻意不改写计划的 ``expected_evidence``：该字段是规划时写下的取证**预期**，
    回灌 Mock 工具的真实返回会让它失去「预期 vs 实际」的比对价值。
    """
    replacements = {"{run_id}": run_id, "INC-{run_id}": incident_ref}
    if "{incident_id}" in json.dumps(scenario.get("plan", {}), ensure_ascii=False):
        replacements["{incident_id}"] = incident_ref

    plan = _substitute(copy.deepcopy(scenario["plan"]), replacements)
    if "incident_ref" in plan:
        plan["incident_ref"] = incident_ref
    return {
        TASK_PLAN_RECIPE: plan,
        TASK_ATTRIBUTE_INCIDENT: _substitute(
            copy.deepcopy(scenario["attribution"]), {**replacements, "ATTR-{run_id}": f"ATTR-{run_id}"}
        ),
    }


class MockPlanningClient:
    """``LLMClient`` 的 Mock 实现：每次规划请求按请求携带的 ``incident_ref`` 现渲染。"""

    model_name = "mock-llm"

    def __init__(self, scenario: dict[str, Any], *, run_id: str) -> None:
        self._scenario = scenario
        self._run_id = run_id
        self.call_log: list[str] = []
        #: 最近一次渲染出的计划，便于测试直接比对占位符替换结果
        self.last_plan: dict[str, Any] | None = None

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        # 记账位置与真实客户端一致：发起调用前先扣预算
        budget.consume_llm_call()
        self.call_log.append(request.task)

        incident_ref = str(request.context_summary.get("incident_ref", ""))
        if request.task == TASK_PLAN_RECIPE and not incident_ref:
            raise LLMOutputInvalid(
                "Mock 规划请求缺少 incident_ref",
                error_code="MOCK_CONTEXT_MISSING",
                detail={"task": request.task},
            )
        payload = render_mock_outputs(
            self._scenario, run_id=self._run_id, incident_ref=incident_ref
        ).get(request.task)
        if payload is None:
            raise LLMOutputInvalid(
                f"Mock LLM 未预置 task={request.task} 的输出",
                error_code="MOCK_RESPONSE_MISSING",
                detail={"task": request.task},
            )
        if request.task == TASK_PLAN_RECIPE:
            self.last_plan = copy.deepcopy(payload)
        budget.record_tokens(tokens_in=0, tokens_out=0)
        return LLMResponse(
            raw=copy.deepcopy(payload), model=self.model_name, tokens_in=0, tokens_out=0
        )
