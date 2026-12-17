"""H03 调用前预算检查测试（需求 84736，方案 8 类 + 例外 2 类，全部假 Provider）。

零真实模型调用：所有 Provider 均为测试替身。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.budget import (
    ENV_ALLOW_NO_BUDGET,
    ENV_BUDGET_MARGIN_RATIO,
    ENV_CHARS_PER_TOKEN,
    ENV_CONTEXT_WINDOW,
    ENV_MAX_OUTPUT_TOKENS,
    ENV_OUTPUT_LIMIT_PARAM,
    ENV_REQUEST_MAX_TOKENS,
    OUTPUT_LIMIT_PARAMS,
    BudgetConfig,
    check_budget,
    load_budget_config,
)
from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline
from openkb_eval.datasets.builder.s2_generate.provider import ProviderNotConfigured
from tests.unit.test_s2_generation import FIXED_TS, FPS, make_context

ALL_ENV = {
    ENV_CONTEXT_WINDOW: "8192",
    ENV_MAX_OUTPUT_TOKENS: "4096",
    ENV_REQUEST_MAX_TOKENS: "2048",
    ENV_CHARS_PER_TOKEN: "2.2",
    ENV_BUDGET_MARGIN_RATIO: "0.1",
    ENV_OUTPUT_LIMIT_PARAM: "max_tokens",
}


class RecordingProvider:
    """记录调用次数的替身（用于断言零 Provider 调用/零额度消耗）。"""

    def __init__(self, output: str = "{}") -> None:
        self.call_count = 0
        self.last_call_report = None
        self._output = output

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:
        self.call_count += 1
        return self._output


def _valid_config(**over: object) -> BudgetConfig:
    base: dict = {
        "context_window": 8192,
        "max_output_tokens": 4096,
        "request_max_tokens": 2048,
        "chars_per_token": 2.2,
        "margin_ratio": 0.1,
        "output_limit_param": "max_tokens",
    }
    base.update(over)
    return BudgetConfig(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ① 配置缺失：真实调用默认阻止
# ---------------------------------------------------------------------------


def test_config_missing_blocks_real_call(tmp_path: Path) -> None:
    provider = RecordingProvider()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="rec",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=None,
        budget_missing=[ENV_CONTEXT_WINDOW, ENV_CHARS_PER_TOKEN],
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert provider.call_count == 0  # 零 Provider 调用
    assert [f.code.value for f in result.failures] == ["BUDGET_CONFIG_MISSING"]
    assert ENV_CONTEXT_WINDOW in result.failures[0].message  # 写明缺哪项
    assert result.summary.counts.budget_blocked == 1
    calls = (tmp_path / "run" / "provider_calls.jsonl").read_text(encoding="utf-8").strip()
    assert calls == ""  # 零额度消耗（无调用留痕）


# ② dry-run 报 unknown（budget 配置缺失时 trial 预检路径；此处验证 load 层语义）


def test_dry_run_reports_unknown_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ALL_ENV:
        monkeypatch.delenv(name, raising=False)
    config, missing, allow = load_budget_config()
    assert config is None and allow is False
    decision = check_budget("x" * 100, config, missing)
    assert decision.verdict == "blocked_config_missing"
    # dry-run 语境：报告 unknown（不判通过）——由 trial 输出层呈现，此处验证判定源


# ③ 非法参数：启动即报错（不静默取默认）


@pytest.mark.parametrize(
    "field,value",
    [
        ("context_window", 0),
        ("max_output_tokens", -1),
        ("request_max_tokens", 0),
        ("chars_per_token", 0.0),
        ("margin_ratio", 1.5),
        ("output_limit_param", "top_k"),
    ],
)
def test_invalid_params_rejected_at_load(field: str, value: object) -> None:
    errors = _valid_config(**{field: value}).validate()
    assert errors, f"{field}={value} 应被拒绝"


def test_invalid_env_raises_not_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ALL_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(ENV_CONTEXT_WINDOW, "abc")  # 非整数
    with pytest.raises(ProviderNotConfigured, match="预算配置"):
        load_budget_config()


def test_request_exceeds_max_output_rejected() -> None:
    errors = _valid_config(request_max_tokens=5000, max_output_tokens=4096).validate()
    assert any(ENV_REQUEST_MAX_TOKENS in e for e in errors)


# ④ 边界值：恰好等于预算 → 通过（>，非 >=）


def test_boundary_exact_budget_passes() -> None:
    # 构造使预算恰好等于窗口：ceil 语义（需求 88715 修正）——
    # est=ceil(100/2.0)=50; margin=ceil(50×0)=0 → 50+100+0=150
    # （历史 int+1 版本为 51+100+1=152，见 test_s2_budget_ceil.py 历史行为登记）
    config = _valid_config(
        context_window=150,
        max_output_tokens=200,
        request_max_tokens=100,
        chars_per_token=2.0,
        margin_ratio=0.0,
    )
    decision = check_budget("x" * 100, config, [])
    assert decision.verdict == "estimate_pass"
    assert decision.budget_total == 150 == config.context_window
    # 超一 token 即阻断
    config2 = _valid_config(
        context_window=149,
        max_output_tokens=200,
        request_max_tokens=100,
        chars_per_token=2.0,
        margin_ratio=0.0,
    )
    assert check_budget("x" * 100, config2, []).verdict == "blocked_context_too_long"


# ⑤ 完整 Prompt 预算含模板全文（非仅证据）


def test_full_prompt_budget_includes_template(tmp_path: Path) -> None:
    from openkb_eval.datasets.builder.s2_generate.prompts import render_qa_d1_prompt

    ctx = make_context("SEED-000001", "a")
    prompt = render_qa_d1_prompt(ctx)
    provider = RecordingProvider()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="rec",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_valid_config(
            context_window=10**9, max_output_tokens=10**8, request_max_tokens=10**7
        ),
    )
    result = pipeline.run([ctx])
    sid, decision = result.budget_decisions[0]
    assert decision.verdict == "estimate_pass"
    # est_input 基于 len(prompt)（模板+全部证据），远大于纯证据字符数
    assert decision.est_input_tokens is not None and decision.est_input_tokens > 300
    assert len(prompt) > 300  # 完整渲染文本（含约千字符模板）


# ⑥ 输出上限参数白名单 + 预留与发送同源


def test_output_limit_param_whitelist() -> None:
    assert {"max_tokens", "max_completion_tokens"} == OUTPUT_LIMIT_PARAMS
    for ok in ("max_tokens", "max_completion_tokens"):
        assert _valid_config(output_limit_param=ok).validate() == []


# ⑦ 超限：CONTEXT_TOO_LONG、零 Provider 调用


def test_over_budget_blocks_with_detail(tmp_path: Path) -> None:
    provider = RecordingProvider()
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="rec",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_valid_config(context_window=100),  # 极小窗口必超限
    )
    result = pipeline.run([make_context("SEED-000001", "a")])
    assert provider.call_count == 0
    failure = result.failures[0]
    assert failure.code.value == "CONTEXT_TOO_LONG"
    assert "est_input=" in failure.message and "context_window=100" in failure.message
    # 不截断证据：Prompt 指纹对应完整渲染文本（由渲染→检查顺序保证，断言决策存在）
    assert result.budget_decisions[0][1].est_input_tokens is not None


# ⑧ 零额度消耗


def test_zero_quota_consumption(tmp_path: Path) -> None:
    pipeline = GenerationPipeline(
        RecordingProvider(),
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="rec",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=_valid_config(context_window=50),
    )
    result = pipeline.run([make_context("SEED-000001", "a"), make_context("SEED-000002", "b")])
    log = (tmp_path / "run" / "provider_calls.jsonl").read_text(encoding="utf-8").strip()
    assert log == ""  # 无任何调用留痕
    assert result.summary.provider_calls == 0
    assert result.summary.counts.budget_blocked == 2


# ---------------------------------------------------------------------------
# 例外行为：默认关闭 + 使用留痕
# ---------------------------------------------------------------------------


def test_no_budget_exception_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # 变量存在（=0）≠ 授权：默认关闭
    monkeypatch.setenv(ENV_ALLOW_NO_BUDGET, "0")
    config, missing, allow = load_budget_config()
    assert allow is False
    # even set to other values
    monkeypatch.setenv(ENV_ALLOW_NO_BUDGET, "true")
    _, _, allow = load_budget_config()
    assert allow is False  # 仅字面 "1" 生效


def test_no_budget_exception_usage_leave_trace(tmp_path: Path) -> None:
    provider = RecordingProvider(
        output=json.dumps(
            {
                "status": "generated",
                "question": "q？",
                "paraphrases": ["p1", "p2"],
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
                        "point": "要点",
                        "doc_id": "doc-a",
                        "span": "annual leave rule a grants 10 days after five years",
                    }
                ],
            },
            ensure_ascii=False,
        )
    )
    pipeline = GenerationPipeline(
        provider,
        batch_id="B-TEST",
        output_dir=tmp_path / "run",
        input_fingerprints=FPS,
        model_name="rec",
        run_mode="real_provider",
        checked_at=FIXED_TS,
        budget_config=None,
        budget_missing=[ENV_CONTEXT_WINDOW],
        budget_allow_no_budget=True,  # 显式开启例外
    )
    pipeline.run([make_context("SEED-000001", "a")])
    assert provider.call_count == 1  # 例外下放行
    summary = json.loads((tmp_path / "run" / "generation_summary.json").read_text(encoding="utf-8"))
    per_seed = summary["budget_check"]["per_seed"]
    assert per_seed[0]["verdict"] == "blocked_config_missing"
    assert per_seed[0]["no_budget_exception_used"] is True  # 使用留痕
    assert summary["budget_check"]["allow_no_budget_exception"] is True
    assert summary["budget_check"]["mode"] == "estimate"
    assert "不构成安全保证" in summary["budget_check"]["note"]  # estimate_pass 不宣称安全
