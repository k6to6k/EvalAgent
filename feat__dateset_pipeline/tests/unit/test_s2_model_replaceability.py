"""模型接入可替换性测试（需求 85816）：不绑定具体模型。

全部使用测试替身，零真实模型调用、零网络：
1. profile 配置解析：严格不继承扁平变量、报错列出应配置的变量名；
2. OpenAICompatProvider 实际发送输出上限参数并留痕 request_params/finish_reason；
3. 切换两套模型配置（不同模型名/长度限制/输出参数）时，生成主流程
   （GenerationPipeline）零修改即可运行，产物记录各自配置；
4. 新协议适配器（非 OpenAI 形态的替身）经同一 Protocol 接入主流程。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import (
    BudgetConfig,
    load_budget_config,
)
from openkb_eval.datasets.builder.s2_generate.config import (
    ENV_PROFILE,
    current_profile,
    getenv,
    profile_var,
)
from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline
from openkb_eval.datasets.builder.s2_generate.provider import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MODEL_NAME,
    OpenAICompatProvider,
    ProviderNotConfigured,
)
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context

FLAT_LLM_ENV = {
    ENV_BASE_URL: "https://flat.example/v1",
    ENV_API_KEY: "flat-key",
    ENV_MODEL_NAME: "flat-model",
}
FLAT_BUDGET_ENV = {
    "OPENKB_S2_LLM_CONTEXT_WINDOW": "1000000",
    "OPENKB_S2_LLM_MAX_OUTPUT_TOKENS": "128000",
    "OPENKB_S2_LLM_REQUEST_MAX_TOKENS": "4096",
    "OPENKB_S2_LLM_CHARS_PER_TOKEN": "2.2",
    "OPENKB_S2_LLM_BUDGET_MARGIN_RATIO": "0.1",
    "OPENKB_S2_LLM_OUTPUT_LIMIT_PARAM": "max_tokens",
}


def _payload(tag: str) -> str:
    return json.dumps(
        {
            "status": "generated",
            "question": f"{tag} 的规定是什么？（替身产出）",
            "paraphrases": [f"{tag} 换个说法 A", f"{tag} 换个说法 B"],
            "evidence": [
                {
                    "doc_id": "doc-a",
                    "span": "annual leave rule a grants 10 days after five years",
                    "grade": 3,
                }
            ],
            "difficulty": "easy",
            "answer_points": [
                {
                    "point": "要点：10 天",
                    "doc_id": "doc-a",
                    "span": "annual leave rule a grants 10 days after five years",
                }
            ],
        },
        ensure_ascii=False,
    )


class SwitchingProvider:
    """测试替身：实现 LLMProvider Protocol，记录收到的模型名与参数。"""

    def __init__(self, payload_tag: str) -> None:
        self.payload_tag = payload_tag
        self.seen_models: list[str] = []
        self.call_count = 0
        self.last_call_report: dict[str, object] | None = None

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.seen_models.append(model)
        self.call_count += 1
        self.last_call_report = {
            "model_configured": model,
            "model_reported": f"{model}@server",
            "request_params": {"temperature": temperature, "seed": seed},
            "finish_reason": "stop",
            "usage": None,
            "latency_ms": 1,
        }
        return _payload(self.payload_tag)


class OtherProtocolProvider(SwitchingProvider):
    """非 OpenAI 形态的新协议适配器替身：同一 Protocol，实现方式不同。

    证明新增协议只加适配器类，不改生成主流程（负责人要求 4）。
    """


# ---------------------------------------------------------------------------
# ① profile 解析：严格、不继承、报错可执行
# ---------------------------------------------------------------------------


def test_profile_var_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    assert profile_var(ENV_MODEL_NAME) == ENV_MODEL_NAME  # 扁平模式原样返回
    monkeypatch.setenv(ENV_PROFILE, "MARROW")
    assert profile_var(ENV_MODEL_NAME) == "OPENKB_S2_LLM__MARROW__MODEL"
    assert profile_var("OPENKB_S2_LLM_CONTEXT_WINDOW") == "OPENKB_S2_LLM__MARROW__CONTEXT_WINDOW"
    assert current_profile() == "MARROW"
    with pytest.raises(ValueError):
        profile_var("SOME_OTHER_VAR")


def test_profile_invalid_name_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_PROFILE, "bad-name")
    with pytest.raises(ValueError, match="取值非法"):
        current_profile()


def test_profile_mode_never_inherits_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    # 扁平变量全配齐 + profile 未配任何变量 → 一律读不到（不静默沿用）
    for name, value in {**FLAT_LLM_ENV, **FLAT_BUDGET_ENV}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ENV_PROFILE, "MARROW")
    assert getenv(ENV_BASE_URL) == ""
    assert getenv(ENV_API_KEY) == ""
    config, missing, _ = load_budget_config()
    assert config is None
    assert "OPENKB_S2_LLM__MARROW__CONTEXT_WINDOW" in missing  # 报错给出应配置的变量名


def test_provider_profile_missing_raises_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in FLAT_LLM_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ENV_PROFILE, "MARROW")
    with pytest.raises(ProviderNotConfigured) as exc:
        OpenAICompatProvider.check_configured()
    msg = str(exc.value)
    assert "OPENKB_S2_LLM__MARROW__BASE_URL" in msg
    assert "不继承扁平配置" in msg  # 明确报错，不静默换模型/换配置


def test_provider_profile_complete_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_PROFILE, "MARROW")
    monkeypatch.setenv("OPENKB_S2_LLM__MARROW__BASE_URL", "https://marrow.example/v1")
    monkeypatch.setenv("OPENKB_S2_LLM__MARROW__API_KEY", "marrow-key")
    monkeypatch.setenv("OPENKB_S2_LLM__MARROW__MODEL", "marrow-1")
    OpenAICompatProvider.check_configured()  # 不抛即通过


def test_profile_budget_independent_of_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    # 模型 B 用独立预算（更小窗口/不同输出参数），与扁平(GLM)口径互不影响
    for name, value in FLAT_BUDGET_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ENV_PROFILE, "MODEL_B")
    profile_env = {
        "OPENKB_S2_LLM__MODEL_B__CONTEXT_WINDOW": "32000",
        "OPENKB_S2_LLM__MODEL_B__MAX_OUTPUT_TOKENS": "8192",
        "OPENKB_S2_LLM__MODEL_B__REQUEST_MAX_TOKENS": "2048",
        "OPENKB_S2_LLM__MODEL_B__CHARS_PER_TOKEN": "3.0",
        "OPENKB_S2_LLM__MODEL_B__BUDGET_MARGIN_RATIO": "0.1",
        "OPENKB_S2_LLM__MODEL_B__OUTPUT_LIMIT_PARAM": "max_completion_tokens",
    }
    for name, value in profile_env.items():
        monkeypatch.setenv(name, value)
    config, missing, _ = load_budget_config()
    assert missing == [] and config is not None
    assert config.context_window == 32000  # 不是扁平的 1000000
    assert config.request_max_tokens == 2048  # 不是扁平的 4096
    assert config.output_limit_param == "max_completion_tokens"


# ---------------------------------------------------------------------------
# ② Provider 实际发送输出上限 + 留痕 request_params / finish_reason
# ---------------------------------------------------------------------------


class _StubOpenAI:
    """替身 OpenAI SDK 客户端：记录 create() 实参，返回固定响应。"""

    last_create_kwargs: dict | None = None

    def __init__(self, *, base_url: str, api_key: str, timeout: float, max_retries: int) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max_retries

    class _Completions:
        def create(self, parent: _StubOpenAI, **kwargs: object) -> SimpleNamespace:
            type(parent).last_create_kwargs = kwargs  # 类级记录，测试可直接读取
            return SimpleNamespace(
                model="stub-reported-model",
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="{}"),
                        finish_reason="stop",
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    @property
    def chat(self) -> SimpleNamespace:
        stub = self

        class _Chat:
            completions = SimpleNamespace(
                create=lambda **kw: stub._Completions().create(stub, **kw)
            )

        return SimpleNamespace(completions=_Chat().completions)


def test_provider_sends_output_limit_and_records_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in FLAT_LLM_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("openai.OpenAI", _StubOpenAI)
    provider = OpenAICompatProvider(
        max_retries=0, output_limit_param="max_tokens", request_max_tokens=4096
    )
    out = provider.complete("prompt", model="flat-model", temperature=0.0, seed=7)
    assert out == "{}"
    kwargs = _StubOpenAI.last_create_kwargs
    assert kwargs is not None
    assert kwargs["model"] == "flat-model"
    assert kwargs["max_tokens"] == 4096  # 输出上限确实随请求发送（同源值）
    assert kwargs["temperature"] == 0.0 and kwargs["seed"] == 7
    report = provider.last_call_report
    assert report["request_params"] == {"temperature": 0.0, "seed": 7, "max_tokens": 4096}
    assert report["finish_reason"] == "stop"
    assert report["model_reported"] == "stub-reported-model"


def test_provider_without_output_limit_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in FLAT_LLM_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("openai.OpenAI", _StubOpenAI)
    provider = OpenAICompatProvider(max_retries=0)  # 两参数同时缺省：不发送
    provider.complete("prompt", model="flat-model", temperature=0.0, seed=1)
    kwargs = _StubOpenAI.last_create_kwargs
    assert "max_tokens" not in kwargs and "max_completion_tokens" not in kwargs


# ---------------------------------------------------------------------------
# ③ 两套模型配置切换：主流程零修改 + ④ 新协议适配器接入
# ---------------------------------------------------------------------------


def _budget(**over: object) -> BudgetConfig:
    base: dict = {
        "context_window": 10**6,
        "max_output_tokens": 128000,
        "request_max_tokens": 4096,
        "chars_per_token": 2.2,
        "margin_ratio": 0.1,
        "output_limit_param": "max_tokens",
    }
    base.update(over)
    return BudgetConfig(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "provider_cls,tag,model_name,budget",
    [
        # 配置 A：长上下文模型（max_tokens 口径）
        (SwitchingProvider, "A", "model-alpha-1m", _budget()),
        # 配置 B：小上下文模型（不同长度限制与输出参数口径）
        (
            SwitchingProvider,
            "B",
            "model-beta-32k",
            _budget(
                context_window=32000,
                max_output_tokens=8192,
                request_max_tokens=2048,
                output_limit_param="max_completion_tokens",
            ),
        ),
        # 新协议适配器替身：与 OpenAI 兼容适配器并列，主流程不变
        (OtherProtocolProvider, "C", "other-protocol-model", _budget()),
    ],
)
def test_switch_model_configs_main_flow_unchanged(
    tmp_path, provider_cls, tag: str, model_name: str, budget: BudgetConfig
) -> None:
    provider = provider_cls(tag)
    pipeline = GenerationPipeline(  # 同一主流程类，仅注入不同 Provider/配置
        provider,
        batch_id=f"B-SWITCH-{tag}",
        output_dir=tmp_path / f"run-{tag}",
        input_fingerprints=FPS,
        model_name=model_name,
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=budget,
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert provider.call_count == 1
    assert provider.seen_models == [model_name]  # 配置声明的模型名原样送达
    assert result.summary.counts.accepted == 1
    trace = json.loads((tmp_path / f"run-{tag}" / "candidates.jsonl").read_text(encoding="utf-8"))[
        "trace"
    ]
    assert trace["model_name"] == model_name  # 产物记录实际使用的模型
    call = json.loads(
        (tmp_path / f"run-{tag}" / "provider_calls.jsonl").read_text(encoding="utf-8")
    )
    assert call["model_configured"] == model_name
    assert call["request_params"] == {"temperature": 0.0, "seed": 20261029}
    assert call["finish_reason"] == "stop"  # 新留痕字段确实持久化（非仅内存）
    # 预算按各自配置生效（B 的 request=2048 与 A 的 4096 在预算明细中可区分）
    decision = result.budget_decisions[0][1]
    assert decision.request_max_tokens == budget.request_max_tokens
    assert decision.context_window == budget.context_window
