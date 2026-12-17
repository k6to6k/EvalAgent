"""97387-①：max_tokens=8192 时前瞻与未知预留动态采用预算配置值（无硬编码 4096 残留）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return batch, ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, run_id: str, keep: list[str], est: int = 100) -> TaskSpec:
    return TaskSpec(
        task_id="T",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=est,
    )


def test_lookahead_uses_configured_8192(tmp_path, monkeypatch) -> None:
    """max_tokens=8192 环境下，前瞻 projected 含 8192（cap 设为使其刚好触顶）。"""
    batch, keep = _batch(tmp_path)
    reg = tmp_path / "reg"
    reg.mkdir()
    # cap = 0(known)+0(reserved)+est 100+8192+5 = 8297 → 触顶
    # 若残留 4096：projected=4197+5=4202 < cap → 不触顶（测试将失败）
    with _trial_env():
        monkeypatch.setenv("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192")
        monkeypatch.setenv("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
        monkeypatch.setenv("OPENKB_S2_LLM_CONTEXT_WINDOW", "128000")
        led = run_batch(
            [_spec(batch, "run-mt8", keep, 100)],
            output_root=tmp_path / "out-mt8",
            id_scan_root=reg,
            declare_new_registry="97387 fixture",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=8_297,
            est_verify=False,
        )
    e = led["tasks"]["T"]
    assert e["status"] == "BUDGET_STOPPED_LOOKAHEAD", e
    assert "输出上限 8192" in str(e.get("note", "")), e.get("note")


def test_unknown_reservation_uses_8192(tmp_path, monkeypatch) -> None:
    """usage unknown（超时）时 est_reserved = est + 8192 + 5%（非 4096）。"""
    batch, keep = _batch(tmp_path)
    reg = tmp_path / "reg"
    reg.mkdir()

    class _TimeoutProvider(_StubProvider):
        def __init__(self) -> None:
            super().__init__([])
            self._n = 0

        def complete(self, prompt, **kw):  # noqa: ANN003
            self._n += 1
            raise TimeoutError("gateway timeout (97387 fixture)")

    with _trial_env():
        monkeypatch.setenv("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192")
        monkeypatch.setenv("OPENKB_S2_LLM_MAX_OUTPUT_TOKENS", "8192")
        monkeypatch.setenv("OPENKB_S2_LLM_CONTEXT_WINDOW", "128000")
        led = run_batch(
            [_spec(batch, "run-rv8", keep, 1000)],
            output_root=tmp_path / "out-rv8",
            id_scan_root=reg,
            declare_new_registry="97387 fixture",
            provider=_TimeoutProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    e = led["tasks"]["T"]
    assert e["requests_usage_unknown"] == 1
    assert e["est_reserved"] == 1000 + 8192 + 50, e["est_reserved"]
