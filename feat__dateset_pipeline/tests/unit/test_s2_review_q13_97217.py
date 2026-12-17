"""97217：Q2 响应形态留痕 + Q3 显式放行门回归。

- Q2：provider last_call_report 增补响应形态证据——response_id、
  message_extra_fields（reasoning_content 等附加字段的存在性/长度/sha/预览）、
  tool_calls_present、usage.completion_tokens_details；MO1 类
  finish=length+content 极短场景在此后可获得构成证据（历史 run 不回写）。
- Q3：显式放行门——账本 pause_gate 存在时：key 不匹配→零调用留 gate_hold；
  key 匹配→解除并清 gate；剩余请求额度不构成自动放行。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


class _ShapeReportProvider(_StubProvider):
    """真实 DONE 路径替身：last_call_report 携带 97217-Q2 新增字段。"""

    def __init__(self) -> None:
        super().__init__([_ok_stub(3)])
        self.last_call_report.update(
            {
                "response_id": "chatcmpl-97217-test",
                "message_extra_fields": {
                    "reasoning_content": {
                        "len": 4021,
                        "sha256": "aa" * 32,
                        "preview": "(reasoning preview…)",
                    }
                },
                "tool_calls_present": False,
                "usage": {
                    "prompt_tokens": 3856,
                    "completion_tokens": 4096,
                    "total_tokens": 7952,
                    "completion_tokens_details": {"reasoning_tokens": 4091},
                },
            }
        )


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return batch, ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, run_id: str, keep: list[str]) -> TaskSpec:
    return TaskSpec(
        task_id="T",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=25,
    )


# ---------------------------------------------------------------------------
# Q2：响应形态留痕（经真实编排落 provider_calls.jsonl）
# ---------------------------------------------------------------------------


def test_q2_response_shape_fields_persisted(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    with _trial_env():
        run_batch(
            [_spec(batch, "run-shape", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_ShapeReportProvider(),
            pre_call_cap=99_999,
            est_verify=False,
        )
    rec = json.loads(
        (root / "run-shape" / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rec["response_id"] == "chatcmpl-97217-test"
    rc = rec["message_extra_fields"]["reasoning_content"]
    assert rc["len"] == 4021 and rc["sha256"], rc
    assert rec["tool_calls_present"] is False
    d = rec["usage"]["completion_tokens_details"]
    assert d == {"reasoning_tokens": 4091}, d
    # 完整性结论可用：finish=length 时 content={ 且 reasoning_len>0 →
    # completion 计数含 reasoning 的证据成立（不再缺证据缺口）


# ---------------------------------------------------------------------------
# Q3：显式放行门
# ---------------------------------------------------------------------------


def _seed_gate(root: Path) -> None:
    lp = root / "task_ledger.json"
    led = json.loads(lp.read_text(encoding="utf-8"))
    led["pause_gate"] = {
        "reason": "重大未决风险（finish=length 原因未确认）——待处置决策",
        "resume_gate_key": "97215-pause-gate",
        "registered_at": "2026-11-24",
    }
    lp.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8")


def _preset_pending(root: Path, run_id: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task_ledger.json").write_text(
        json.dumps(
            {
                "usage_total": 0,
                "tasks": {"T": {"status": "PENDING", "run_id": run_id, "usage_total": 0}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_q3_gate_blocks_without_matching_key(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    _preset_pending(root, "run-g")
    _seed_gate(root)
    stub = _StubProvider([_ok_stub(1)])
    # 错误 key / 缺 key：零调用
    for key in ("wrong-key", None):
        with _trial_env():
            led = run_batch(
                [_spec(batch, "run-g", keep)],
                output_root=root,
                id_scan_root=tmp_path,
                declare_new_registry="test fixture: fresh registry (97218-②)",
                provider=stub,
                pre_call_cap=99_999,
                est_verify=False,
                resume_gate_key=key,
            )
        assert stub.calls == 0, f"key={key} 时不得调用"
        assert "gate_hold" in led, led.keys()
        assert led["gate_hold"]["attempted_resume_gate_key"] == key
        assert led["tasks"]["T"]["status"] == "PENDING", "暂停未解除不得执行"


def test_q3_gate_releases_with_exact_key(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    _preset_pending(root, "run-g2")
    _seed_gate(root)
    stub = _StubProvider([_ok_stub(1)])
    with _trial_env():
        led = run_batch(
            [_spec(batch, "run-g2", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
            resume_gate_key="97215-pause-gate",
            gate_resume_basis="97215 批准范围+用户显式解除指令（测试依据示例）",
        )
    assert stub.calls == 1, "匹配 key 且提供依据应放行执行"
    assert "pause_gate_released" in led and "pause_gate" not in led
    assert led["tasks"]["T"]["status"] == "DONE"

    # 97316-③：key 匹配但缺放行依据 → 零调用拒绝（不得仅记录缺依据后继续）
    root3 = tmp_path / "root3"
    _preset_pending(root3, "run-g3")
    _seed_gate(root3)
    stub3 = _StubProvider([_ok_stub(1)])
    with _trial_env():
        led3 = run_batch(
            [_spec(batch, "run-g3", keep)],
            output_root=root3,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub3,
            pre_call_cap=99_999,
            est_verify=False,
            resume_gate_key="97215-pause-gate",  # key 正确但无 gate_resume_basis
        )
    assert stub3.calls == 0, "缺放行依据必须零调用"
    assert led3["gate_hold"]["note"].startswith("key 匹配但未提供放行依据")
    assert led3["tasks"]["T"]["status"] == "PENDING"
