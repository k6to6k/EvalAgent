"""98802：异常路径不残留旧 last_call_report——complete() 开始即清空。

背景：pack_runner 身份守卫在任务的调用以传输异常（404/超时等）失败时仍会执行
（95966-② 失败调用也落 provider_calls 行 → settled.calls_total>0），修复前同一
Provider 实例上读到的是上一次成功调用的旧报告——证据错位（用别的响应核对本
任务身份）。修复：complete() 首行清空 self.last_call_report——任何抛错路径
（前置校验/超时配置/SDK 调用上抛）离开后均为 None；守卫对 None 走 __skip__。
本回归离线（伪 SDK 客户端，零网络零真实凭据）；成功路径覆盖语义不变。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402
from test_s2_d1_guards_98704 import _ok_json, _specs  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.pack_runner import run_batch  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    OpenAICompatProvider,
    ProviderNotConfigured,
)


class _OkClient:
    """伪 SDK 客户端：成功响应（model 回显与配置一致）。"""

    def __init__(self) -> None:
        msg = MagicMock()
        msg.content = "{}"
        msg.model_extra = {}
        msg.tool_calls = None
        choice = MagicMock()
        choice.message = msg
        choice.finish_reason = "stop"
        resp = MagicMock()
        resp.choices = [choice]
        resp.usage = None
        resp.model = "GLM-5.3"
        resp.id = "resp-ok"
        self._resp = resp
        self.completions = self
        self.chat = self

    def create(self, **kw):  # noqa: ANN003
        return self._resp


class _RaiseClient:
    """伪 SDK 客户端：SDK 调用抛传输异常（404/超时上抛等价形态，离线）。"""

    def __init__(self) -> None:
        self.completions = self
        self.chat = self

    def create(self, **kw):  # noqa: ANN003
        raise RuntimeError("simulated transport failure (offline 98802)")


def _env(**over):
    return {
        "OPENKB_S2_LLM_BASE_URL": "http://gateway.test/v1",
        "OPENKB_S2_LLM_API_KEY": "k",
        "OPENKB_S2_LLM_MODEL": "GLM-5.3",
        "OPENKB_S2_LLM_TIMEOUT_SECONDS": "120",
        **over,
    }


def _complete_with(env, client, prov=None, prompt="p") -> OpenAICompatProvider:
    """真实 OpenAICompatProvider.complete() 走伪 SDK 客户端（零网络）。"""
    import types

    import openkb_eval.datasets.builder.s2_generate.provider as prov_mod

    with patch.object(prov_mod, "profile_getenv", side_effect=lambda name: env.get(name)):
        fake_openai_mod = types.SimpleNamespace(OpenAI=lambda **kw: client)
        with patch.dict(sys.modules, {"openai": fake_openai_mod}):
            if prov is None:
                prov = OpenAICompatProvider(max_retries=0)
            prov.complete(prompt, model="GLM-5.3", temperature=0.0, seed=1)
    return prov


def test_success_sets_fresh_report() -> None:
    """成功返回 → last_call_report 为本次响应新报告（覆盖语义不变）。"""
    prov = _complete_with(_env(), _OkClient())
    assert prov.last_call_report is not None
    assert prov.last_call_report["model_configured"] == "GLM-5.3"
    assert prov.last_call_report["model_reported"] == "GLM-5.3"


def test_sdk_exception_clears_stale_report() -> None:
    """SDK 调用抛错 → 报告为 None，不残留上一次成功调用的旧报告。"""
    prov = _complete_with(_env(), _OkClient())
    assert prov.last_call_report is not None
    with pytest.raises(RuntimeError, match="simulated transport"):
        _complete_with(_env(), _RaiseClient(), prov, prompt="p2")
    assert prov.last_call_report is None, "异常路径不得保留旧报告"


def test_preflight_exception_clears_stale_report() -> None:
    """前置校验抛错（如缺 API_KEY）→ 同样清空，不残留旧报告。"""
    prov = _complete_with(_env(), _OkClient())
    assert prov.last_call_report is not None
    with pytest.raises(ProviderNotConfigured):
        _complete_with(_env(OPENKB_S2_LLM_API_KEY=None), _OkClient(), prov)
    assert prov.last_call_report is None


class _ClearingRaiseProvider(OpenAICompatProvider):
    """离线替身：按真实 98802 语义实现——complete() 开始清空、成功才设报告、
    第二次调用抛传输异常（generate.py 记 PROVIDER_ERROR 行，calls_total>0）。"""

    def __init__(self, payload: str) -> None:
        super().__init__(max_retries=0)
        self._payload = payload
        self.calls = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        self.last_call_report = None  # 与真实 Provider 98802 修复同语义
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("simulated transport failure (offline 98802)")
        self.last_call_report = {
            "model_configured": "GLM-5.3",
            "model_reported": "glm-5.3",
            "request_params": {"temperature": temperature, "seed": seed},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "latency_ms": 1,
        }
        return self._payload


def test_guard_skips_identity_on_provider_error_task(tmp_path) -> None:
    """pack_runner 消费路径回归：任务调用以传输异常失败（calls_total>0）时，
    守卫读到 None → __skip__ 不触发身份暂停——该任务按真实失败码记账。"""
    sandbox = tmp_path / "pc98802"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    prov = _ClearingRaiseProvider(_ok_json(batch))
    out = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            _specs(batch, ["T1", "T2"]),
            output_root=out,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98802)",
            provider=prov,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["T1"]["status"] == "DONE"
    e2 = led["tasks"]["T2"]
    assert not str(e2["status"]).startswith("PAUSED_MODEL_IDENTITY"), (
        "传输失败任务不得以他人旧报告触发身份暂停"
    )
    assert "PROVIDER_ERROR" in json.dumps(e2), "按真实失败码留痕"
    assert not (out / "pause_state.json").exists(), "无身份暂停持久化"
