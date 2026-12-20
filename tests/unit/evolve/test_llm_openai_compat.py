"""OpenAI 兼容真实 LLM 客户端独立测试。

全部使用 ``httpx.MockTransport`` 或本地假 HTTP 服务，**不访问真实模型服务**，
也不读取 ``OPENKB_EVALAGENT_LLM_*`` 中的任何真实取值(测试自造占位值)。
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
import pytest

from openkb_eval.agent_core.config import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MAX_RETRIES,
    ENV_MODEL,
    ENV_TIMEOUT_S,
    EvalAgentLLMConfig,
    load_evalagent_llm_config,
)
from openkb_eval.agent_core.errors import ConfigError, LLMBudgetExceeded
from openkb_eval.evolve.context import BudgetLedger
from openkb_eval.evolve.llm.base import LLMClient, LLMMessage, LLMRequest
from openkb_eval.evolve.llm.openai_compat import (
    CHAT_COMPLETIONS_PATH,
    LLMCallFailed,
    LLMResponseInvalid,
    OpenAICompatClient,
)

#: 仅用于测试的假 Key。真实 Key 永不进入测试文件。
FAKE_KEY = "sk-test-only-not-a-real-key"
BASE_URL = "https://llm.example.test/v1"
MODEL = "test-model"


def _config(**overrides: Any) -> EvalAgentLLMConfig:
    values: dict[str, Any] = {
        "base_url": BASE_URL,
        "api_key": FAKE_KEY,
        "model": MODEL,
        "timeout_s": 60.0,
        "max_retries": 0,
    }
    values.update(overrides)
    return EvalAgentLLMConfig(**values)


def _request() -> LLMRequest:
    return LLMRequest(
        task="plan_recipe",
        messages=(
            LLMMessage(role="system", content="你是规划者"),
            LLMMessage(role="user", content="Incident=INC-1"),
        ),
        schema_name="EvalRecipe",
    )


def _ok_body(content: Any, *, usage: dict[str, Any] | None = None, model: str = "test-model-2026") -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "chatcmpl-test",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return body


def _client(handler: Any, config: EvalAgentLLMConfig | None = None) -> OpenAICompatClient:
    return OpenAICompatClient(config or _config(), transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# 1. 构造与配置
# ---------------------------------------------------------------------------


def test_client_implements_protocol() -> None:
    client = _client(lambda request: httpx.Response(200, json=_ok_body("{}")))
    try:
        assert isinstance(client, LLMClient)
        assert client.model_name == MODEL
        assert client.max_retries == 0
    finally:
        client.close()


@pytest.mark.parametrize("missing_field", ["base_url", "api_key", "model"])
def test_incomplete_config_is_rejected_without_leaking_values(missing_field: str) -> None:
    config = _config(**{missing_field: ""})
    with pytest.raises(ConfigError) as exc_info:
        OpenAICompatClient(config)
    message = str(exc_info.value)
    assert "OPENKB_EVALAGENT_LLM_" in message  # 只报缺失的变量名
    assert FAKE_KEY not in message


# ---------------------------------------------------------------------------
# 2. 正常请求与响应解析
# ---------------------------------------------------------------------------


def test_max_output_tokens_omitted_by_default() -> None:
    """默认 max_output_tokens=0：请求体不得携带该键（部分模型服务会拒绝未知键）。"""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body('{"recipe_id": "RCP-1", "steps": []}'))

    with _client(handler) as client:
        client.complete(_request(), BudgetLedger(llm_call_limit=10))
    assert "max_tokens" not in captured["body"]
    assert "max_completion_tokens" not in captured["body"]


def test_max_output_tokens_field_is_configurable() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body('{"recipe_id": "RCP-1", "steps": []}'))

    cfg = _config(max_output_tokens=512, output_token_field="max_completion_tokens")
    with _client(handler, cfg) as client:
        client.complete(_request(), BudgetLedger(llm_call_limit=10))
    assert captured["body"]["max_completion_tokens"] == 512
    assert "max_tokens" not in captured["body"]


def test_normal_request_url_model_headers_and_parsing() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["method"] = request.method
        captured["authorization"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=_ok_body(
                '{"recipe_id": "RCP-1", "steps": []}',
                usage={"prompt_tokens": 11, "completion_tokens": 7},
            ),
        )

    with _client(handler) as client:
        response = client.complete(_request(), BudgetLedger(llm_call_limit=10))

    assert captured["method"] == "POST"
    assert captured["url"] == BASE_URL + CHAT_COMPLETIONS_PATH
    assert captured["body"]["model"] == MODEL
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "你是规划者"},
        {"role": "user", "content": "Incident=INC-1"},
    ]
    assert captured["authorization"] == f"Bearer {FAKE_KEY}"
    assert response.raw == {"recipe_id": "RCP-1", "steps": []}
    assert response.model == "test-model-2026"
    assert (response.tokens_in, response.tokens_out) == (11, 7)


def test_missing_usage_does_not_fabricate_tokens() -> None:
    with _client(lambda request: httpx.Response(200, json=_ok_body("{}"))) as client:
        response = client.complete(_request(), BudgetLedger())
    assert (response.tokens_in, response.tokens_out) == (0, 0)


def test_repr_never_contains_api_key() -> None:
    with _client(lambda request: httpx.Response(200, json=_ok_body("{}"))) as client:
        assert FAKE_KEY not in repr(client)
        assert FAKE_KEY not in repr(_config())


# ---------------------------------------------------------------------------
# 3. 响应异常
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "expect_code"),
    [
        ("", "LLM_RESPONSE_EMPTY"),
        ("   ", "LLM_RESPONSE_EMPTY"),
        ("not-json", "LLM_OUTPUT_INVALID"),
        ("[1, 2, 3]", "LLM_OUTPUT_INVALID"),
    ],
)
def test_content_must_be_non_empty_json_object(content: str, expect_code: str) -> None:
    with _client(lambda request: httpx.Response(200, json=_ok_body(content))) as client:
        with pytest.raises(LLMResponseInvalid) as exc_info:
            client.complete(_request(), BudgetLedger())
    assert exc_info.value.error_code == expect_code


def test_missing_choices_is_response_invalid() -> None:
    with _client(lambda request: httpx.Response(200, json={"model": "m"})) as client:
        with pytest.raises(LLMResponseInvalid):
            client.complete(_request(), BudgetLedger())


def test_non_json_http_body_is_response_invalid() -> None:
    with _client(lambda request: httpx.Response(200, content=b"<html>oops</html>")) as client:
        with pytest.raises(LLMResponseInvalid) as exc_info:
            client.complete(_request(), BudgetLedger())
    assert exc_info.value.error_code == "LLM_RESPONSE_INVALID"


# ---------------------------------------------------------------------------
# 4. HTTP 错误、网络异常、超时
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expect_code"),
    [
        (401, "LLM_CALL_AUTH_FAILED"),
        (403, "LLM_CALL_AUTH_FAILED"),
        (429, "LLM_CALL_RATE_LIMITED"),
        (500, "LLM_CALL_SERVER_ERROR"),
    ],
)
def test_http_errors_are_mapped_and_redacted(status: int, expect_code: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # 服务端回显密钥的场景:客户端错误信息里也不得出现 Key
        return httpx.Response(status, text=f"echo {request.headers.get('authorization')}")

    with _client(handler) as client:
        with pytest.raises(LLMCallFailed) as exc_info:
            client.complete(_request(), BudgetLedger())
    error = exc_info.value
    assert error.error_code == expect_code
    assert FAKE_KEY not in error.message
    assert FAKE_KEY not in json.dumps(error.detail, ensure_ascii=False)


def test_network_error_is_call_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with _client(handler) as client:
        with pytest.raises(LLMCallFailed) as exc_info:
            client.complete(_request(), BudgetLedger())
    assert exc_info.value.error_code == "LLM_CALL_NETWORK_ERROR"
    assert FAKE_KEY not in exc_info.value.message


def test_timeout_is_call_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    with _client(handler) as client:
        with pytest.raises(LLMCallFailed) as exc_info:
            client.complete(_request(), BudgetLedger())
    assert exc_info.value.error_code == "LLM_CALL_TIMEOUT"


# ---------------------------------------------------------------------------
# 5. 预算计数
# ---------------------------------------------------------------------------


def test_budget_exhausted_sends_no_request() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=_ok_body("{}"))

    budget = BudgetLedger(llm_call_limit=1)
    budget.consume_llm_call()  # 占满额度
    with _client(handler) as client:
        with pytest.raises(LLMBudgetExceeded):
            client.complete(_request(), budget)
    assert calls == []


def test_each_request_counts_exactly_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body("{}", usage={"prompt_tokens": 3, "completion_tokens": 4}))

    budget = BudgetLedger(llm_call_limit=5)
    with _client(handler) as client:
        client.complete(_request(), budget)
        client.complete(_request(), budget)
    assert budget.llm_calls == 2


def test_failed_request_still_counts_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    budget = BudgetLedger(llm_call_limit=5)
    with _client(handler) as client:
        with pytest.raises(LLMCallFailed):
            client.complete(_request(), budget)
    # 口径:请求已发出即计一次(失败不退款)
    assert budget.llm_calls == 1


def test_token_usage_is_recorded_into_budget() -> None:
    """响应 usage 应回填进预算账本的 tokens_in/out（仅统计，不影响 llm_calls）。"""
    budget = BudgetLedger(llm_call_limit=5)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_ok_body(
                '{"recipe_id": "RCP-1", "steps": []}',
                usage={"prompt_tokens": 11, "completion_tokens": 7},
            ),
        )

    with _client(handler) as client:
        client.complete(_request(), budget)

    assert budget.tokens_in == 11
    assert budget.tokens_out == 7
    assert budget.tokens_total == 18
    assert budget.llm_calls == 1  # token 回填不改变调用计数


def test_token_soft_warning_does_not_stop_run() -> None:
    """token 达软预算只触发 is_token_warning，不抛异常、不停止。"""
    budget = BudgetLedger(llm_call_limit=5, token_budget=10)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_ok_body(
                '{"recipe_id": "RCP-1", "steps": []}',
                usage={"prompt_tokens": 6, "completion_tokens": 6},
            ),
        )

    with _client(handler) as client:
        response = client.complete(_request(), budget)  # 不抛异常

    assert response.tokens_in == 6 and response.tokens_out == 6
    assert budget.tokens_total == 12  # 超过 token_budget=10
    assert budget.is_token_warning is True
    assert budget.token_warning_emitted is True
    assert budget.llm_calls == 1  # 软预警不拦截调用


def test_token_budget_zero_means_no_warning() -> None:
    """token_budget 默认 0：不设软预算，永不触发 is_token_warning。"""
    budget = BudgetLedger(llm_call_limit=5)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_ok_body(
                '{"recipe_id": "RCP-1", "steps": []}',
                usage={"prompt_tokens": 999, "completion_tokens": 999},
            ),
        )

    with _client(handler) as client:
        client.complete(_request(), budget)

    assert budget.is_token_warning is False
    assert budget.token_warning_emitted is False


# ---------------------------------------------------------------------------
# 6. 配置读取与 Judge 隔离
# ---------------------------------------------------------------------------


def test_config_reads_evalagent_names_only() -> None:
    env = {
        ENV_BASE_URL: BASE_URL,
        ENV_API_KEY: FAKE_KEY,
        ENV_MODEL: MODEL,
        ENV_TIMEOUT_S: "30",
        ENV_MAX_RETRIES: "2",
        "OPENKB_JUDGE_PROVIDER": "openai",
        "OPENKB_JUDGE_MODEL": "gpt-4o-mini",
        "OPENKB_JUDGE_API_KEY": "sk-judge-not-used",
    }
    config = load_evalagent_llm_config(env)
    assert config.is_complete
    assert config.model == MODEL
    assert config.timeout_s == 30.0
    assert config.max_retries == 2
    # Judge 配置不会参与诊断模型配置
    assert "judge" not in config.api_key


def test_judge_vars_alone_do_not_satisfy_evalagent_config() -> None:
    config = load_evalagent_llm_config(
        {"OPENKB_JUDGE_PROVIDER": "openai", "OPENKB_JUDGE_MODEL": "x", "OPENKB_JUDGE_API_KEY": "y"}
    )
    assert not config.is_complete
    assert set(config.missing_env) == {ENV_BASE_URL, ENV_API_KEY, ENV_MODEL}


def test_config_defaults_and_invalid_numbers() -> None:
    config = load_evalagent_llm_config({ENV_BASE_URL: "http://x", ENV_API_KEY: "k", ENV_MODEL: "m"})
    assert (config.timeout_s, config.max_retries) == (60.0, 0)
    with pytest.raises(ConfigError):
        load_evalagent_llm_config({ENV_TIMEOUT_S: "abc"})
    with pytest.raises(ConfigError):
        load_evalagent_llm_config({ENV_MAX_RETRIES: "-1"})


def test_config_error_never_echoes_value() -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_evalagent_llm_config({ENV_TIMEOUT_S: "secret-value-x"})
    assert "secret-value-x" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 7. 本地假 HTTP 服务(真实 socket,验证 URL/头/响应全链路)
# ---------------------------------------------------------------------------


class _FakeServer:
    def __init__(self) -> None:
        received: dict[str, Any] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server 约定
                length = int(self.headers.get("content-length", "0"))
                received["path"] = self.path
                received["authorization"] = self.headers.get("authorization")
                received["body"] = json.loads(self.rfile.read(length) or b"{}")
                payload = json.dumps(
                    _ok_body('{"ok": true}', usage={"prompt_tokens": 2, "completion_tokens": 3}),
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 静默日志
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self.received = received

    def __enter__(self) -> _FakeServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"


def test_local_fake_server_end_to_end() -> None:
    with _FakeServer() as server:
        config = _config(base_url=server.base_url)
        with OpenAICompatClient(config) as client:
            response = client.complete(_request(), BudgetLedger(llm_call_limit=3))

    assert server.received["path"] == "/v1" + CHAT_COMPLETIONS_PATH
    assert server.received["authorization"] == f"Bearer {FAKE_KEY}"
    assert server.received["body"]["model"] == MODEL
    assert response.raw == {"ok": True}
    assert (response.tokens_in, response.tokens_out) == (2, 3)
