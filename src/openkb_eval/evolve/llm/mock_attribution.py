"""归因阶段的 Mock 客户端：按**本轮证据**渲染预置归因，而不是回放固定文本。

为什么需要单独的客户端：
    ``MockPlanningClient`` 按场景 YAML 回放固定输出，与请求内容无关。
    用它测归因只能证明「代码能跑通」，无法证明「证据不足时会真的给出补查项」
    ——因为无论输入什么，它都返回同一份归因。

本客户端的两条约束：
1. **证据可回指**：渲染出的 ``evidence_chain`` 只引用请求里真实存在的证据 ID；
   预置答案引用了不存在的 ID 时直接报错（``MOCK_EVIDENCE_MISSING``），
   避免夹具与行动阶段的实际产出脱节。
2. **按夹具选择**：通过 ``fixture`` 指定使用哪份预置归因（sufficient / insufficient /
   conflict），由测试或 Demo 显式选择，不在客户端里做业务判断。
"""

from __future__ import annotations

import copy
import re
from typing import Any

from openkb_eval.agent_core.errors import LLMOutputInvalid
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMRequest, LLMResponse
from openkb_eval.evolve.llm.mock_client import TASK_ATTRIBUTE_INCIDENT

#: 请求中证据清单的标记（``attribution_prompt.build_attribution_user_prompt`` 生成）
_EVIDENCE_SECTION = "【证据】"
_SECTION_SPLIT = re.compile(r"\n\n(?=【)")
_EVIDENCE_ID = re.compile(r'"evidence_id"\s*:\s*"([^"]+)"')


class MockAttributionClient:
    """``LLMClient`` 的归因专用 Mock：按夹具渲染，并校验证据引用真实存在。"""

    model_name = "mock-attribution"

    def __init__(
        self,
        attribution: dict[str, Any],
        *,
        run_id: str,
        proposals: list[dict[str, Any]] | None = None,
    ) -> None:
        """:param attribution: ``AttributionOutput.attribution`` 的预置内容。
        :param proposals: ``AttributionOutput.change_proposals`` 的预置内容。
        """
        self._attribution = copy.deepcopy(attribution)
        self._proposals = copy.deepcopy(proposals or [])
        self._run_id = run_id
        self.call_log: list[str] = []
        #: 最近一次渲染出的 payload，便于测试比对占位符替换结果
        self.last_output: dict[str, Any] | None = None

    def complete(self, request: LLMRequest, budget: BudgetLedger) -> LLMResponse:
        budget.consume_llm_call()
        self.call_log.append(request.task)

        available = _evidence_ids_in(request)
        payload = self._render(available)
        _assert_evidence_exists(payload, available)
        self.last_output = copy.deepcopy(payload)
        budget.record_tokens(tokens_in=0, tokens_out=0)
        return LLMResponse(
            raw=copy.deepcopy(payload), model=self.model_name, tokens_in=0, tokens_out=0
        )

    # -- 内部 --------------------------------------------------------------

    def _render(self, available: set[str]) -> dict[str, Any]:
        replacements = {
            "{run_id}": self._run_id,
            "{first_evidence}": (sorted(available)[0] if available else ""),
        }
        return {
            "attribution": _substitute(self._attribution, replacements),
            "change_proposals": _substitute(self._proposals, replacements),
        }


def _substitute(payload: Any, replacements: dict[str, str]) -> Any:
    if isinstance(payload, str):
        return replacements.get(payload, payload)
    if isinstance(payload, list):
        return [_substitute(item, replacements) for item in payload]
    if isinstance(payload, dict):
        return {key: _substitute(value, replacements) for key, value in payload.items()}
    return payload


def _evidence_ids_in(request: LLMRequest) -> set[str]:
    """从请求的 user 消息里取出【证据】分块中的 evidence_id 清单。"""
    for message in request.messages:
        if message.role != "user":
            continue
        for section in _SECTION_SPLIT.split(message.content):
            if section.startswith(_EVIDENCE_SECTION):
                return set(_EVIDENCE_ID.findall(section))
    return set()


def _assert_evidence_exists(payload: dict[str, Any], available: set[str]) -> None:
    attribution = payload.get("attribution") or {}
    cited = [entry.get("evidence_id") for entry in attribution.get("evidence_chain") or []]
    for proposal in payload.get("change_proposals") or []:
        cited += list(proposal.get("evidence_chain") or [])
    missing = sorted({c for c in cited if c and c not in available})
    if missing:
        raise LLMOutputInvalid(
            f"Mock 归因引用了本轮不存在的证据: {missing}",
            error_code="MOCK_EVIDENCE_MISSING",
            detail={"missing": missing, "available": sorted(available)},
        )


__all__ = ["MockAttributionClient"]


# TASK_ATTRIBUTE_INCIDENT 在此重导出，便于测试直接 import
assert TASK_ATTRIBUTE_INCIDENT == "attribute_incident"
