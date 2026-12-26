"""A4.2-1 模型请求有界重试专项测试。

覆盖：首次失败重试成功、401/403 不可重试、连续异常达上限、Retry-After、
重试时间限制、重试期间预算耗尽、max_retries=0、业务输出非法不重试、
调用计数/Token/异常留痕正确。

全部用 ``httpx.MockTransport``，不访问真实模型服务；sleep 注入 0 等待并记录。
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from openkb_eval.agent_core.config import EvalAgentLLMConfig
from openkb_eval.agent_core.errors import LLMBudgetExceeded
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import (
    LLMCallFailed,
    LLMResponseInvalid,
    OpenAICompatClient,
)

FAKE_KEY = "sk-test-only-not-a-real-key"
BASE_URL = "https://llm.example.test/v1"
MODEL = "test-model"


def _config(max_retries: int = 1, timeout_s: float = 60.0) -> EvalAgentLLMConfig:
    return EvalAgentLLMConfig(
        base_url=BASE_URL, api_key=FAKE_KEY, model=MODEL,
        timeout_s=timeout_s, max_retries=max_retries,
    )


def _request() -> LLMRequest:
    return LLMRequest(
        task="plan_recipe",
        messages=(LLMMessage(role="user", content="hi"),),
        schema_name="EvalRecipe",
    )


def _ok_body(content: str = '{"ok": true}', *, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "x", "model": MODEL,
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


def _make(handler: Any, max_retries: int = 1, timeout_s: float = 60.0):
    sleeps: list[float] = []
    client = OpenAICompatClient(
        _config(max_retries=max_retries, timeout_s=timeout_s),
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda d: sleeps.append(d),
    )
    return client, sleeps


# ---------------------------------------------------------------------------
# 1. 首次失败后重试成功
# ---------------------------------------------------------------------------


def test_first_failure_then_success_retries() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json=_ok_body())

    client, sleeps = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        resp = client.complete(_request(), budget)
    finally:
        client.close()
    assert resp.raw == {"ok": True}
    assert calls["n"] == 2
    assert budget.llm_calls == 2  # 首次 + 重试各计一次
    assert sleeps == [1.0]  # 首次退避 1s


# ---------------------------------------------------------------------------
# 2. 401/403 等不可重试
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status,code", [(401, "LLM_CALL_AUTH_FAILED"), (403, "LLM_CALL_AUTH_FAILED")])
def test_auth_error_not_retried(status: int, code: str) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(status, json={"error": "denied"})

    client, sleeps = _make(handler, max_retries=2)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        with pytest.raises(LLMCallFailed) as exc:
            client.complete(_request(), budget)
    finally:
        client.close()
    assert exc.value.error_code == code
    assert calls["n"] == 1  # 不重试
    assert budget.llm_calls == 1
    assert sleeps == []


# ---------------------------------------------------------------------------
# 3. 连续异常达到重试上限
# ---------------------------------------------------------------------------


def test_consecutive_failures_exhaust_retries() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "down"})

    client, sleeps = _make(handler, max_retries=2)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        with pytest.raises(LLMCallFailed) as exc:
            client.complete(_request(), budget)
    finally:
        client.close()
    assert exc.value.error_code == "LLM_CALL_SERVER_ERROR"
    assert calls["n"] == 3  # 首次 + 2 次重试
    assert budget.llm_calls == 3
    assert exc.value.detail["retry_count"] == 2
    assert exc.value.detail["attempts"] == 3
    assert sleeps == [1.0, 2.0]  # 指数退避


# ---------------------------------------------------------------------------
# 4. 重试时间限制及 Retry-After 处理
# ---------------------------------------------------------------------------


def test_retry_after_honored() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": "rate"}, headers={"Retry-After": "5"})
        return httpx.Response(200, json=_ok_body())

    client, sleeps = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 2
    assert sleeps == [5.0]  # 采用服务端 Retry-After


def test_retry_after_is_capped() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, json={"error": "rate"}, headers={"Retry-After": "3600"})
        return httpx.Response(200, json=_ok_body())

    client, sleeps = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert sleeps == [30.0]  # 封顶 30s，不无限等待


def test_backoff_is_capped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    client, sleeps = _make(handler, max_retries=4)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        with pytest.raises(LLMCallFailed):
            client.complete(_request(), budget)
    finally:
        client.close()
    assert sleeps == [1.0, 2.0, 4.0, 8.0]  # 1/2/4/8，封顶 8s


# ---------------------------------------------------------------------------
# 5. 重试过程中预算耗尽
# ---------------------------------------------------------------------------


def test_budget_exhausted_during_retry_stops_requests() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "down"})

    client, sleeps = _make(handler, max_retries=2)
    budget = BudgetLedger(llm_call_limit=1)  # 只够首次请求
    try:
        with pytest.raises(LLMBudgetExceeded):
            client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 1  # 未发出第二次请求
    assert budget.llm_calls == 1


# ---------------------------------------------------------------------------
# 6. max_retries=0
# ---------------------------------------------------------------------------


def test_max_retries_zero_no_retry() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "down"})

    client, _ = _make(handler, max_retries=0)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        with pytest.raises(LLMCallFailed):
            client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 1
    assert budget.llm_calls == 1


# ---------------------------------------------------------------------------
# 7. 模型业务输出非法时不触发客户端重试
# ---------------------------------------------------------------------------


def test_invalid_business_output_not_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=_ok_body("not-json-content"))

    client, sleeps = _make(handler, max_retries=2)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        with pytest.raises(LLMResponseInvalid):
            client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 1  # 业务输出非法不重试
    assert budget.llm_calls == 1
    assert sleeps == []


# ---------------------------------------------------------------------------
# 8. 调用计数、Token 统计及异常留痕
# ---------------------------------------------------------------------------


def test_token_stats_only_from_successful_response() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "down"})  # 无 usage
        return httpx.Response(200, json=_ok_body(usage={"prompt_tokens": 11, "completion_tokens": 7}))

    client, _ = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert budget.llm_calls == 2
    assert budget.tokens_in == 11
    assert budget.tokens_out == 7


def test_usage_absent_stays_zero() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body())  # 无 usage

    client, _ = _make(handler, max_retries=0)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert budget.tokens_in == 0
    assert budget.tokens_out == 0  # 不伪造用量


# ---------------------------------------------------------------------------
# 9. 暂时性网络异常 / 超时可重试
# ---------------------------------------------------------------------------


def test_timeout_is_retryable() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.TimeoutException("timeout", request=request)
        return httpx.Response(200, json=_ok_body())

    client, sleeps = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 2
    assert budget.llm_calls == 2
    assert sleeps == [1.0]


def test_network_error_is_retryable() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("connect", request=request)
        return httpx.Response(200, json=_ok_body())

    client, sleeps = _make(handler, max_retries=1)
    budget = BudgetLedger(llm_call_limit=10)
    try:
        client.complete(_request(), budget)
    finally:
        client.close()
    assert calls["n"] == 2
    assert budget.llm_calls == 2
