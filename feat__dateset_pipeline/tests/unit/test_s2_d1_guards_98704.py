"""98704-③：D1 生产入口两项守卫离线夹具验证（零模型调用）。

① 模型身份守卫：真实 OpenAICompatProvider 子类（离线，不走 SDK/网络）回显
   model_reported≠配置 → 候选目录隔离改名 __quarantined_identity、账本
   PAUSED_MODEL_IDENTITY_MISMATCH、pause_state.json 持久化、后续任务
   SKIPPED_PAUSED 零调用、不重试不切模型；回显一致 → 不误伤正常 DONE。
② 连续两个已调用任务未形成候选（不要求同码）→ no_candidate_hold + pause_gate
   （resume_gate_key=no_candidate_stop），第三任务零调用；同码场景仍由
   COMMON_QUALITY_HOLD 优先（既有 97724 回归覆盖，不双计）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)
from test_s2_pack_runner_94893 import _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)
from openkb_eval.datasets.builder.s2_generate.provider import (  # noqa: E402
    OpenAICompatProvider,
)


def _specs(batch: Path, ids: list[str]) -> list[TaskSpec]:
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    return [
        TaskSpec(
            task_id=t,
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id=f"run-98704-{t}",
            keep_chunks=keep,
            knowledge_point="kp",
            angle="a",
            est_input_tokens=25,
        )
        for t in ids
    ]


def _ok_json(batch: Path) -> str:
    from openkb_eval.datasets.builder.s2_generate.evidence_units import build_evidence_unit_index

    unit = next(
        u for i in build_evidence_unit_index(ctx_like(batch)).values() for u in i.units if not u.is_table
    )
    return json.dumps(
        {
            "status": "generated",
            "question": "（98704 夹具）该约定的内容是什么？",
            "paraphrases": ["改写一", "改写二"],
            "difficulty": "medium",
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [
                {"point": unit.text[:12], "unit_id": unit.unit_id},
                {"point": unit.text[12:24] or unit.text[:12], "unit_id": unit.unit_id},
            ],
        },
        ensure_ascii=False,
    )


def ctx_like(batch: Path):
    return (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )


class _IdentityEchoProvider(OpenAICompatProvider):
    """离线替身：继承真实 Provider（isinstance 通过），complete 不走 SDK。

    report 携带真实通道身份键（model_configured/model_reported），按构造参数
    决定回显一致或不符。
    """

    def __init__(self, configured: str, reported: str | None) -> None:
        super().__init__(max_retries=0)
        self._configured = configured
        self._reported = reported
        self.calls = 0

    def complete(self, prompt: str, *, model: str, temperature: float, seed: int) -> str:  # noqa: ARG002
        self.calls += 1
        self.last_call_report = {
            "model_configured": self._configured,
            "model_reported": self._reported,
            "request_params": {"temperature": temperature, "seed": seed},
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "latency_ms": 1,
        }
        return self._payload


def test_identity_mismatch_quarantines_and_persists_pause(tmp_path) -> None:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    prov = _IdentityEchoProvider("GLM-5.3", "deepseek-flash")
    prov._payload = _ok_json(batch)
    out = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            _specs(batch, ["T1", "T2"]),
            output_root=out,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98704)",
            provider=prov,
            pre_call_cap=99_999,
            est_verify=False,
        )
    e1 = led["tasks"]["T1"]
    assert e1["status"] == "PAUSED_MODEL_IDENTITY_MISMATCH"
    assert e1["fail_reason"] == "MODEL_IDENTITY_MISMATCH"
    assert led["tasks"]["T2"]["status"] == "SKIPPED_PAUSED"
    assert prov.calls == 1, "身份暂停后不重试、后续任务零调用"
    qdir = out / "run-98704-T1__quarantined_identity"
    assert qdir.is_dir(), "候选目录隔离改名"
    assert not (out / "run-98704-T1").exists()
    ps = json.loads((out / "pause_state.json").read_text(encoding="utf-8"))
    assert ps["paused"] is True and ps["reason"] == "MODEL_IDENTITY_MISMATCH"
    assert ps["model_reported"] == "deepseek-flash" and ps["model_configured"] == "GLM-5.3"
    # 存在 pause_state 时再次执行被拒绝（持久化暂停，不自动续跑）
    try:
        with _trial_env():
            run_batch(
                _specs(batch, ["T2"]),
                output_root=out,
                id_scan_root=sandbox,
                declare_new_registry="test fixture: fresh registry (98704)",
                provider=_IdentityEchoProvider("GLM-5.3", "glm-5.3"),
                pre_call_cap=99_999,
                est_verify=False,
            )
    except ValueError as exc:
        assert "持久化暂停" in str(exc)
    else:
        raise AssertionError("pause_state 存在时须拒绝执行")


def test_identity_unconfirmed_same_path(tmp_path) -> None:
    sandbox = tmp_path / "pc2"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    prov = _IdentityEchoProvider("GLM-5.3", None)
    prov._payload = _ok_json(batch)
    with _trial_env():
        led = run_batch(
            _specs(batch, ["T1"]),
            output_root=tmp_path / "out",
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98704)",
            provider=prov,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["T1"]["status"] == "PAUSED_MODEL_IDENTITY_UNCONFIRMED"
    assert led["tasks"]["T1"]["fail_reason"] == "MODEL_IDENTITY_UNCONFIRMED"
    assert (tmp_path / "out" / "pause_state.json").exists()


def test_identity_match_not_affected(tmp_path) -> None:
    sandbox = tmp_path / "pc3"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    prov = _IdentityEchoProvider("GLM-5.3", "glm-5.3")
    prov._payload = _ok_json(batch)
    with _trial_env():
        led = run_batch(
            _specs(batch, ["T1"]),
            output_root=tmp_path / "out",
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98704)",
            provider=prov,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["T1"]["status"] == "DONE"
    assert not (tmp_path / "out" / "pause_state.json").exists()


def test_no_candidate_hold_two_called_any_code(tmp_path) -> None:
    """不同失败码的两个已调用任务（零候选）→ NO_CANDIDATE_HOLD，第三任务零调用。"""
    sandbox = tmp_path / "pc4"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    # B=非法 JSON（PARSE_INVALID_JSON）；C=refused（REFUSED）——不同码、均零候选
    prov = _StubProvider(["{not-json", json.dumps({"status": "refused"}, ensure_ascii=False), "ok"])
    out = tmp_path / "out"
    with _trial_env():
        led = run_batch(
            _specs(batch, ["B", "C", "D"]),
            output_root=out,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98704)",
            provider=prov,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert prov.calls == 2, "D 不得发起调用"
    assert led["tasks"]["D"]["status"] == "PENDING"
    assert "NO_CANDIDATE_HOLD" in (led["tasks"]["D"].get("note") or "")
    gate = led.get("pause_gate") or {}
    assert gate.get("resume_gate_key") == "no_candidate_stop"
    assert led.get("no_candidate_hold") is True
    assert led["no_candidate_hold_tasks"] == ["B", "C"]
    # 显式放行后 D 可继续（不重触发）
    with _trial_env():
        led2 = run_batch(
            _specs(batch, ["D"]),
            output_root=out,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (98704)",
            provider=_StubProvider(["ok"]),
            pre_call_cap=99_999,
            est_verify=False,
            resume_gate_key="no_candidate_stop",
            gate_resume_basis="98704 夹具：人工核后放行",
        )
    assert "pause_gate_released" in led2
