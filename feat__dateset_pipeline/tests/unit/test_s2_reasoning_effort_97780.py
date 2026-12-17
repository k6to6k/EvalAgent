"""97780：可选 reasoning_effort 接入回归——未配置保持旧请求、显式配置贯穿最终请求
与留痕、显式非法值 fail-fast 不回退；MockTransport 走 OpenAICompatProvider 真实路径
（verify_97776 同口径），不把 SDK 能发送当作服务端已生效。"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    OpenAICompatProvider,
    ProviderNotConfigured,
)


class _CaptureClient:
    """捕获 create() 调用参数的伪 SDK 客户端（MockTransport 等价形态）。"""

    def __init__(self, *, reasoning_tokens: int = 0) -> None:
        self.captured: dict = {}
        details = MagicMock()
        details.reasoning_tokens = reasoning_tokens
        usage = MagicMock()
        usage.prompt_tokens = 10
        usage.completion_tokens = 5
        usage.total_tokens = 15
        usage.completion_tokens_details = details
        msg = MagicMock()
        msg.content = "{}"
        msg.model_extra = {}
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = usage
        resp.model = "GLM-5.3"
        resp.id = "probe-1"
        self._resp = resp
        self.completions = self
        self.chat = self

    def create(self, **kw):  # noqa: ANN003
        self.captured = kw
        return self._resp


def _env(**over):
    return {
        "OPENKB_S2_LLM_BASE_URL": "http://gateway.test/v1",
        "OPENKB_S2_LLM_API_KEY": "k",
        "OPENKB_S2_LLM_MODEL": "GLM-5.3",
        **over,
    }


def _run(env, reasoning_tokens=0):
    import openkb_eval.datasets.builder.s2_generate.provider as prov_mod

    with patch.object(prov_mod, "profile_getenv", side_effect=lambda name: env.get(name)):
        client = _CaptureClient(reasoning_tokens=reasoning_tokens)
        import types

        fake_openai_mod = types.SimpleNamespace(OpenAI=lambda **kw: client)
        with patch.dict(sys.modules, {"openai": fake_openai_mod}):
            prov = OpenAICompatProvider(max_retries=0)
            out = prov.complete("p", model="GLM-5.3", temperature=0.0, seed=1)
    assert out == "{}"
    return client, prov


def test_unset_keeps_legacy_request(tmp_path) -> None:
    """未配置 OPENKB_S2_LLM_REASONING_EFFORT → 请求体不含该键（旧请求不变）。"""
    env = _env(OPENKB_S2_LLM_TIMEOUT_SECONDS="120")
    client, prov = _run(env)
    assert "reasoning_effort" not in client.captured
    assert "reasoning_effort" not in (prov.last_call_report or {}).get("request_params", {})
    assert client.captured["temperature"] == 0.0
    assert client.captured["seed"] == 1


def test_explicit_low_reaches_sdk_and_report(tmp_path) -> None:
    """显式配置 low → 最终 SDK 请求带 reasoning_effort=low 且 request_params 留痕。"""
    env = _env(OPENKB_S2_LLM_TIMEOUT_SECONDS="120", OPENKB_S2_LLM_REASONING_EFFORT="low")
    client, prov = _run(env)
    assert client.captured["reasoning_effort"] == "low"
    assert (prov.last_call_report or {})["request_params"]["reasoning_effort"] == "low"
    # 其余参数不变
    assert client.captured["temperature"] == 0.0
    assert client.captured["seed"] == 1


def test_explicit_invalid_value_fails_fast(tmp_path) -> None:
    """显式配置但非法值 → ProviderNotConfigured（不偷偷丢参数回退旧请求）。"""
    env = _env(OPENKB_S2_LLM_TIMEOUT_SECONDS="120", OPENKB_S2_LLM_REASONING_EFFORT="extreme")
    with pytest.raises(ProviderNotConfigured, match="非法"):
        _run(env)


def test_explicit_empty_string_behaves_as_unset(tmp_path) -> None:
    """显式空串=未配置（不发送该键）。"""
    env = _env(OPENKB_S2_LLM_TIMEOUT_SECONDS="120", OPENKB_S2_LLM_REASONING_EFFORT="")
    client, prov = _run(env)
    assert "reasoning_effort" not in client.captured
    assert "reasoning_effort" not in (prov.last_call_report or {}).get("request_params", {})
