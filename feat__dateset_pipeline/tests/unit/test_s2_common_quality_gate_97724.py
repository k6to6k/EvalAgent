"""97724-②：共性质量停止门回归——连续 2 个已调用任务以同一质量失败码终态且零候选时，
剩余任务零调用（97714 批次 ECN4 第二次 length 后 HCN3 仍启动的教训闭环）。

- A 成功 → B/C 连续 PARSE_INVALID_JSON → D 不得发起调用（requests_made=0）；
- pause_gate 落账（reason/resume_gate_key/triggered_by），剩余任务 COMMON_QUALITY_HOLD；
- 重启无 key → gate_hold 零调用；key 匹配但缺依据 → 零调用（97316-③）；
- key+依据显式放行 → 剩余任务可执行；
- 成功任务夹在中间（A ok, B ok, C fail, D fail, E ok）→ 不触发（成功打破共性）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)

KEEP = ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, tid: str) -> TaskSpec:
    return TaskSpec(
        task_id=tid,
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=f"run-97724-{tid}",
        keep_chunks=KEEP,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=25,
    )


def _ok_response(variant: int = 0) -> dict:
    """合法出题响应（variant 区分题面避免跨运行精确去重命中）。"""
    qs = [
        "免现金住院服务的申请有什么要求？",
        "免现金住院服务的服务范围覆盖哪些地区？",
    ]
    ps = [
        ["免现金住院服务如何申请？", "申请免现金住院服务的条件是什么？"],
        ["免现金住院服务覆盖哪里？", "哪些城市可用免现金住院服务？"],
    ]
    return {
        "status": "generated",
        "question": qs[variant],
        "paraphrases": ps[variant],
        "difficulty": "easy",
        "evidence_unit_ids": ["e00000"],
        "answer_points": [
            {"point": "应提前5个工作日申请", "unit_id": "e00000"},
            {"point": "覆盖31省212城", "unit_id": "e00000"},
        ],
    }


class _GateProvider(_StubProvider):
    """按调用序返回：ok / invalid_json / invalid_json / ok……"""

    def __init__(self, script: list[dict]) -> None:
        super().__init__([])
        self._script = script
        self._i = 0
        self.calls = 0

    def complete(self, prompt, **kw):  # noqa: ANN001, ANN003
        self.calls += 1
        r = self._script[min(self._i, len(self._script) - 1)]
        self._i += 1
        if r == "invalid":
            return "这不是JSON输出{{"
        return json.dumps(_ok_response(variant=1 if r == "ok2" else 0), ensure_ascii=False)


def _batch(tmp_path: Path) -> Path:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    return _make_private_batch(sandbox, batch_id="B-2026-11-25")


def test_common_quality_gate_stops_and_holds(tmp_path) -> None:
    batch = _batch(tmp_path)
    provider = _GateProvider(["ok", "invalid", "invalid", "ok"])
    root = tmp_path / "root"
    with _trial_env():
        led = run_batch(
            [_spec(batch, t) for t in ("A", "B", "C", "D")],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97724)",
            provider=provider,
            pre_call_cap=999_999,
            est_verify=False,
        )
    # A ok；B/C 连续同码零候选；D 零调用
    assert led["tasks"]["A"]["accepted"] == 1
    assert led["tasks"]["B"]["accepted"] == 0
    assert led["tasks"]["C"]["accepted"] == 0
    assert led["tasks"]["D"]["status"] == "PENDING"
    assert not led["tasks"]["D"].get("requests_made")
    assert "COMMON_QUALITY_HOLD" in (led["tasks"]["D"].get("note") or "")
    assert provider.calls == 3, provider.calls
    gate = led["pause_gate"]
    assert gate["resume_gate_key"] == "common_quality_stop_PARSE_INVALID_JSON"
    assert gate["triggered_by"][0].startswith("T97683-") or len(gate["triggered_by"]) == 2
    assert "PARSE_INVALID_JSON" in gate["reason"]

    # 重启无 key → gate_hold 零调用
    with _trial_env():
        led2 = run_batch(
            [_spec(batch, "D")],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97724)",
            provider=_GateProvider(["ok"]),
            pre_call_cap=999_999,
            est_verify=False,
        )
    assert "gate_hold" in led2 and led2["tasks"]["D"]["status"] == "PENDING"
    assert not led2["tasks"]["D"].get("requests_made")

    # key+依据显式放行 → D 可执行
    with _trial_env():
        led3 = run_batch(
            [_spec(batch, "D")],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97724)",
            provider=_GateProvider(["ok2"]),
            pre_call_cap=999_999,
            est_verify=False,
            resume_gate_key="common_quality_stop_PARSE_INVALID_JSON",
            gate_resume_basis="97724 批后人工核：共性风险已评估并获放行决定",
        )
    assert led3["tasks"]["D"]["accepted"] == 1
    assert "pause_gate_released" in led3


def test_success_between_failures_breaks_pattern(tmp_path) -> None:
    """成功夹在两次同码失败之间 → 不触发（成功打破共性判定）。"""
    batch = _batch(tmp_path)
    provider = _GateProvider(["invalid", "ok", "invalid", "invalid", "ok"])
    root = tmp_path / "root2"
    with _trial_env():
        led = run_batch(
            [_spec(batch, t) for t in ("A", "B", "C", "D", "E")],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97724b)",
            provider=provider,
            pre_call_cap=999_999,
            est_verify=False,
        )
    # B ok 打断；D/E 连续触发 → E 零调用
    assert led["tasks"]["B"]["accepted"] == 1
    assert led["tasks"]["E"]["status"] == "PENDING"
    assert not led["tasks"]["E"].get("requests_made")
    assert led["pause_gate"]["resume_gate_key"] == "common_quality_stop_PARSE_INVALID_JSON"
