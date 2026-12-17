# -*- coding: utf-8 -*-
"""105683 单测：请求体输出上限字段与预算预留同源一致（离线，零模型调用）。

生产口径（授权留痕考古）：OPENKB_S2_LLM_* 六变量按 99813/103965 批值注入
→ load_budget_config 的预算预留值与 Provider 发送值同源同值（同一
REQUEST_MAX_TOKENS），请求体携带网关支持的标准键 max_tokens=8192。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    OUTPUT_LIMIT_PARAMS,
    OpenAICompatProvider,
    ProviderNotConfigured,
)

PROD_ENV = {
    "OPENKB_S2_LLM_CONTEXT_WINDOW": "128000",
    "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "8192",
    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "8192",
    "OPENKB_S2_LLM_CHARS_PER_TOKEN": "2.2",
    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.05",
    "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
}


@pytest.fixture
def prod_env(monkeypatch, tmp_path):
    for k, v in PROD_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("OPENKB_S2_LLM_PROFILE", raising=False)
    monkeypatch.setenv("OPENKB_S2_QUOTA_LEDGER", str(tmp_path / "quota_test.json"))
    return monkeypatch


def test_gateway_supported_output_limit_key_in_whitelist():
    assert "max_tokens" in OUTPUT_LIMIT_PARAMS
    assert "max_completion_tokens" in OUTPUT_LIMIT_PARAMS


def test_budget_config_loads_prod_values(prod_env):
    cfg, missing, _ = load_budget_config()
    assert cfg is not None and missing == []
    assert cfg.request_max_tokens == 8192
    assert cfg.max_output_tokens == 8192
    assert cfg.output_limit_param == "max_tokens"
    assert cfg.chars_per_token == 2.2 and cfg.margin_ratio == 0.05
    assert cfg.context_window == 128_000


def test_send_value_equals_budget_reservation(prod_env):
    """同源一致：Provider 请求体发送值 == BudgetConfig 预算预留值（同一变量）。"""
    cfg, _, _ = load_budget_config()
    provider = OpenAICompatProvider(
        max_retries=0,
        output_limit_param=cfg.output_limit_param,
        request_max_tokens=cfg.request_max_tokens)
    assert provider.max_retries == 0                    # 授权路径强制零重试
    assert provider.output_limit_param == "max_tokens"  # 网关支持的标准键
    assert provider.request_max_tokens == cfg.request_max_tokens == 8192
    # complete() 的注入逻辑（provider.py）：仅当两参数同时配置才随请求发送
    # output_limit[provider.output_limit_param] = provider.request_max_tokens
    assert provider.output_limit_param in OUTPUT_LIMIT_PARAMS


def test_output_limit_pair_must_be_provided_together(prod_env):
    with pytest.raises(ProviderNotConfigured):
        OpenAICompatProvider(output_limit_param="max_tokens", request_max_tokens=None)
    with pytest.raises(ProviderNotConfigured):
        OpenAICompatProvider(output_limit_param=None, request_max_tokens=8192)
    with pytest.raises(ProviderNotConfigured):
        OpenAICompatProvider(output_limit_param="bad_param", request_max_tokens=8192)
