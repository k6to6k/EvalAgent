"""96230：最终 model 必须等于已绑定的执行配置——传值链回归。

背景（95959 B22 404 根因）：pack_runner 曾以
``getattr(effective_provider, "model_name", "provider")`` 构造管线——
OpenAICompatProvider 无 model_name 属性，字面量 "provider" 作为模型名
发到网关（SDK 传输层请求 JSON ``model="provider"``）→ 404 model route
not found → 公司中台 original_model_code 两条 "provider" 未解析记录。
本文件锁定：
- resolve_model_name：唯一来源=执行配置（profile 感知环境变量）；缺失/占位值
  /配置字段名一律抛错（不硬编码只允许某一模型，检查以执行配置为准）；
- run_batch 执行前检查：占位值在 Provider 构造/调用之前即被拒绝（零调用）；
- 离线传输层捕获（真 openai SDK + httpx.MockTransport，零联网）：最终请求
  JSON 的 model/路径/参数类型与执行配置一致，输出上限随请求发送。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    BUDGET_ENV,
    _make_private_batch,
)


def _budget_env(monkeypatch, *, model: str) -> None:
    """显式预算环境（等价 _trial_env 的 BUDGET_ENV，但模型名可控不被覆盖）。"""
    for k, v in BUDGET_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", model)


from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    ProviderNotConfigured,
    resolve_model_name,
)


class _CountingStub:
    """替身：只计数不产出——用于验证执行前检查在任何调用之前生效。"""

    calls = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        self.calls += 1
        return json.dumps({"status": "cannot_generate", "reason": "stub"}, ensure_ascii=False)


def _one_spec(batch: Path, keep: list[str]) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="T1",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-mb-96230",
            keep_chunks=keep,
            est_input_tokens=15,
        )
    ]


def test_resolve_model_name_strict_and_denylist(monkeypatch) -> None:
    """①解析唯一来源=执行配置；占位值/字段名/空值全部拒绝；模型名不设白名单。"""
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "stub-model-96230")
    assert resolve_model_name() == "stub-model-96230"
    # 不硬编码允许集：任意非占位模型名均应通过（如非 GLM 名称）
    monkeypatch.setenv("OPENKB_S2_LLM_MODEL", "some-other-model-v9")
    assert resolve_model_name() == "some-other-model-v9"
    # 占位值/配置字段名：大小写不敏感拒绝
    for bad in ("provider", "Provider", "MODEL", "model_name", " base_url ", "api_key", ""):
        monkeypatch.setenv("OPENKB_S2_LLM_MODEL", bad)
        with pytest.raises(ProviderNotConfigured):
            resolve_model_name()
    # 缺失（执行前显式删除）
    monkeypatch.delenv("OPENKB_S2_LLM_MODEL", raising=False)
    with pytest.raises(ProviderNotConfigured):
        resolve_model_name()


def test_run_batch_rejects_placeholder_model_pre_call(tmp_path, monkeypatch) -> None:
    """②执行前检查：占位值/缺失在 Provider 任何调用之前抛错（零调用）。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    stub = _CountingStub()
    for bad in ("provider", ""):
        _budget_env(monkeypatch, model=bad)
        with pytest.raises(ProviderNotConfigured):
            run_batch(
                _one_spec(batch, keep),
                output_root=tmp_path / "out",
                id_scan_root=sandbox,
                declare_new_registry="test fixture: fresh registry (97218-②)",
                provider=stub,
                pre_call_cap=10_000,
                est_verify=False,
            )
        assert stub.calls == 0, "占位值必须在任何模型调用之前被拒绝"
    monkeypatch.delenv("OPENKB_S2_LLM_MODEL", raising=False)
    with pytest.raises(ProviderNotConfigured):
        run_batch(
            _one_spec(batch, keep),
            output_root=tmp_path / "out2",
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert stub.calls == 0


def test_run_batch_sends_configured_model_offline(tmp_path, monkeypatch) -> None:
    """③离线传输层捕获：真 SDK + MockTransport（零联网）走同一 run_batch 入口。

    最终请求 JSON 的 model 必须等于执行配置；路径 /chat/completions；
    参数类型正确；输出上限随请求发送（与 trial 入口一致）。
    """
    import httpx
    import openai

    captured: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(
            {
                "method": request.method,
                "url": str(request.url),
                "auth_header_present": bool(request.headers.get("authorization")),
                "model": body.get("model"),
                "temperature": body.get("temperature"),
                "seed": body.get("seed"),
                "max_tokens": body.get("max_tokens"),
                "messages_count": len(body.get("messages", [])),
            }
        )
        # 离线模拟网关 404（复现历史失败形态；不联网）
        return httpx.Response(
            404,
            headers={"x-request-id": "offline-96230"},
            json={"error": {"message": "model route not found", "code": "model_not_found"}},
        )

    class _InterceptedOpenAI(openai.OpenAI):
        def __init__(self, **kwargs):
            kwargs["http_client"] = httpx.Client(
                base_url=kwargs.get("base_url"), transport=httpx.MockTransport(_handler)
            )
            super().__init__(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", _InterceptedOpenAI)
    _budget_env(monkeypatch, model="stub-model-96230")
    monkeypatch.setenv("OPENKB_S2_LLM_BASE_URL", "http://stub.invalid/v1")
    monkeypatch.setenv("OPENKB_S2_LLM_API_KEY", "stub-key-not-a-secret")

    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    out = tmp_path / "out"
    led = run_batch(
        _one_spec(batch, keep),
        output_root=out,
        id_scan_root=sandbox,
        declare_new_registry="test fixture: fresh registry (97218-②)",
        pre_call_cap=99_999,
        est_verify=False,
    )
    assert captured, "应捕获到一次 SDK 传输层请求（离线拦截）"
    req = captured[0]
    # 核心：最终 model 必须等于已绑定的执行配置（不得出现占位/字段名）
    assert req["model"] == "stub-model-96230", req["model"]
    assert req["method"] == "POST" and req["url"].endswith("/chat/completions")
    assert req["auth_header_present"] is True
    assert isinstance(req["temperature"], float) and req["temperature"] == 0.0
    assert isinstance(req["seed"], int)
    assert req["messages_count"] == 1
    # 96230-③：输出上限随请求发送（trial 对齐；_trial_env 设 REQUEST_MAX_TOKENS=2048）
    assert req["max_tokens"] == 2048
    # 链路终点登记一致：summary 的 provider.name 即执行配置模型名
    summary = json.loads(
        (out / "run-mb-96230" / "generation_summary.json").read_text(encoding="utf-8")
    )
    assert summary["provider"]["name"] == "stub-model-96230"
    # 离线 404 → PROVIDER_ERROR 留痕（不冒充成功）
    assert led["tasks"]["T1"]["status"] == "DONE" and led["tasks"]["T1"]["accepted"] == 0


def test_historical_scene_literal_provider_root_cause() -> None:
    """④历史现场（一手证据，非倒推）：B22 两失败 run 的 summary 自带
    provider.name="provider"；同环境成功 trial run 为 "GLM-5.3"。"""
    gen_run = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run")
    if not gen_run.exists():
        pytest.skip("历史 run 目录不在本环境")
    for run in ("batch_95959_B22/run-95953-B22-S5", "batch_95959_B22/run-95953-B22-S4"):
        d = json.loads((gen_run / run / "generation_summary.json").read_text(encoding="utf-8"))
        assert d["provider"]["name"] == "provider", run
        assert d["failures_by_code"].get("PROVIDER_ERROR") == 1
    ok = json.loads(
        (gen_run / "run-20261119T-C1R-C0002" / "generation_summary.json").read_text(
            encoding="utf-8"
        )
    )
    assert ok["provider"]["name"] == "GLM-5.3"
