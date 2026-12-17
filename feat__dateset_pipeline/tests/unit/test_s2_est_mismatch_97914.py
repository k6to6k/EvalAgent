"""97914-①：真实渲染 est 核对回归——「真实长 prompt 但传 est=3」零调用。

- 正常冻结任务（est 与实际渲染同量级）→ 正常通过；
- est=3（97904 批次事故形态：执行脚本内联除数笔误）→ 调用前拒绝（0 调用）；
- est 远大于实际（虚高）→ 同样拒绝；
- trial env chars_per_token=1.0 → est 必须和执行入口的实渲染字符数精确一致。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    _render_prompt_for_est,
    run_batch,
)

KEEP = ["ins-prodA-terms-v1#c1"]


def _spec(batch, tid: str, est: int) -> TaskSpec:
    return TaskSpec(
        task_id=tid,
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=f"run-97914-{tid}",
        keep_chunks=KEEP,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=est,
    )


class _OkProvider(_StubProvider):
    def __init__(self, batch: Path) -> None:
        super().__init__([])
        self._response = _ok_response(batch)
        self.calls = 0

    def complete(self, prompt, **kw):  # noqa: ANN001, ANN003
        self.calls += 1
        return self._response


def _batch(tmp_path: Path) -> Path:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    return _make_private_batch(sandbox, batch_id="B-2026-11-25")


def _ok_response(batch: Path) -> str:
    """94893 _ok_stub 同口径（空列表——结构可接受即可，est 核对不关注候选质量）。"""
    import json as J

    return J.dumps(
        {
            "status": "generated",
            "question": "（替身）est 核对任务的约定是什么？",
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            "evidence_unit_ids": [],
            "answer_points": [],
        },
        ensure_ascii=False,
    )


def test_normal_est_passes(tmp_path) -> None:
    """正常冻结任务：在 1 字符/token 的夹具配置下使用完整渲染精确长度。"""
    batch = _batch(tmp_path)
    prov = _OkProvider(batch)
    spec = _spec(batch, "OK", 0)
    spec.est_input_tokens = len(_render_prompt_for_est(spec))
    with _trial_env():
        led = run_batch(
            [spec],
            output_root=tmp_path / "root",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97914)",
            provider=prov,
            pre_call_cap=999_999,
            est_verify=True,
        )
    e = led["tasks"]["OK"]
    assert e["status"] == "DONE", e
    assert e.get("fail_reason") != "EST_INPUT_TOKENS_MISMATCH"
    assert prov.calls == 1, "est 核对通过——请求已发出"


def test_long_prompt_with_est3_rejected_zero_calls(tmp_path) -> None:
    """97904 事故形态：真实长 prompt（~300 字符）但传 est=3 → 调用前拒绝（0 调用）。"""
    batch = _batch(tmp_path)
    prov = _OkProvider(batch)
    with _trial_env():
        led = run_batch(
            [_spec(batch, "BAD", 3)],
            output_root=tmp_path / "root2",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97914)",
            provider=prov,
            pre_call_cap=999_999,
            est_verify=True,
        )
    e = led["tasks"]["BAD"]
    assert e["status"] == "FAILED"
    assert e.get("fail_reason") == "EST_INPUT_TOKENS_MISMATCH"
    assert "EST_INPUT_TOKENS_MISMATCH" in (e.get("note") or "")
    assert prov.calls == 0, "est 核对拒绝后不得发起调用"
    assert "est=3" in (e.get("note") or ""), "note 保留原值供勘误"


def test_inflated_est_rejected(tmp_path) -> None:
    """est 虚高（远大于实际渲染）→ 同样拒绝。"""
    batch = _batch(tmp_path)
    prov = _OkProvider(batch)
    with _trial_env():
        led = run_batch(
            [_spec(batch, "HIGH", 500_000)],
            output_root=tmp_path / "root3",
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97914)",
            provider=prov,
            pre_call_cap=999_999_999,
            est_verify=True,
        )
    e = led["tasks"]["HIGH"]
    assert e["status"] == "FAILED"
    assert e.get("fail_reason") == "EST_INPUT_TOKENS_MISMATCH"
    assert prov.calls == 0
