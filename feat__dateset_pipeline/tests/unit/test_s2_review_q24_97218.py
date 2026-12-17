"""97218-②/④/⑤：编号入口约束 / 公开面无预览 / 渲染三同源回归。

- ②：新空输出目录＋历史已占编号——登记根指向含历史的树时分配跳过已占（不与
  历史同号）；登记根=输出目录本身/其子目录 → 调用前 ValueError 零调用拒绝；
  登记根无历史且非恢复且无显式声明 → 拒绝；显式 declare_new_registry 放行留痕。
- ④：provider 形态留痕不含附加字段预览/原文（公开面仅存在性/长度/sha）。
- ⑤：同一渲染结果用于请求存档与指纹——存档 body sha256 == provider_calls
  prompt_fingerprint（三同源：archive==发送体==指纹输入，96730 已覆盖前两者）。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest  # noqa: E402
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


def _ok_body(uid: str, q: str, pp: list[str]) -> str:

    return json.dumps(
        {
            "status": "generated",
            "question": q,
            "paraphrases": pp,
            "difficulty": "medium",
            "evidence_unit_ids": [uid],
            "answer_points": [
                {"point": "本服务不限次数使用（概括表述）", "unit_id": uid},
                {"point": "申请须提前五个工作日提交", "unit_id": uid},
            ],
        },
        ensure_ascii=False,
    )


def test_registry_constraint_and_no_reallocation(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    from openkb_eval.datasets.builder.s2_generate.evidence_units import build_evidence_unit_index
    from openkb_eval.datasets.builder.s2_generate.pack_runner import _make_context

    _idx = build_evidence_unit_index(_make_context(_spec(batch, "run-a", keep)))
    _uid = next(iter(next(iter(_idx.values())).units)).unit_id
    # 统一登记树：先在树内跑一题占 QAD1-0001（隔离 97217 同号场景的历史形态）
    reg_root = tmp_path / "gen_run"
    reg_root.mkdir()
    first_out = reg_root / "batchA"
    with _trial_env():
        led_a = run_batch(
            [_spec(batch, "run-a", keep)],
            output_root=first_out,
            id_scan_root=reg_root,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_body(_uid, "任务甲的约定是什么？", ["甲改一", "甲改二"])]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led_a["tasks"]["T"]["status"] == "DONE", led_a["tasks"]["T"]
    _ca = [
        x
        for x in (first_out / "run-a" / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert _ca, led_a["tasks"]["T"].get("failures_by_code")
    cid_a = json.loads(
        (first_out / "run-a" / "candidates.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )["case"]["case_id"]

    # 新批目录（batchB）+ 登记根=统一树（含 batchA 历史）→ 分配跳过已占
    second_out = reg_root / "batchB"
    with _trial_env():
        run_batch(
            [_spec(batch, "run-b", keep)],
            output_root=second_out,
            id_scan_root=reg_root,
            provider=_StubProvider(
                [_ok_body(_uid, "任务乙的使用规则是什么？", ["乙改一", "乙改二"])]
            ),
            pre_call_cap=99_999,
            est_verify=False,
        )
    cid_b = json.loads(
        (second_out / "run-b" / "candidates.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )["case"]["case_id"]
    assert cid_a != cid_b, "新批必须跳过历史已占编号（不与 batchA 同号）"
    assert cid_a == "QAD1-0001" and cid_b == "QAD1-0002", (cid_a, cid_b)

    # 登记根=输出目录本身 → 调用前拒绝（零调用）
    stub = _StubProvider([_ok_stub(3)])
    with pytest.raises(ValueError, match="不得等于或包含"), _trial_env():
        run_batch(
            [_spec(batch, "run-x", keep)],
            output_root=second_out,
            id_scan_root=second_out,
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert stub.calls == 0

    # 登记根无历史+非恢复+无声明 → 拒绝
    empty_root = tmp_path / "empty_reg"
    empty_root.mkdir()
    with pytest.raises(ValueError, match="编号起始无法确认"), _trial_env():
        run_batch(
            [_spec(batch, "run-y", keep)],
            output_root=tmp_path / "outY",
            id_scan_root=empty_root,
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert stub.calls == 0


def test_shape_report_has_no_preview(tmp_path) -> None:
    """97218-④：公开面形态留痕仅存在性/长度/sha——无预览/原文。"""
    import inspect

    from openkb_eval.datasets.builder.s2_generate import provider as prov_mod

    src = inspect.getsource(prov_mod)
    assert '"preview"' not in src, "公开面不得包含附加字段预览键"
    assert "present" in src and "sha256" in src


def test_archive_body_matches_fingerprint(tmp_path) -> None:
    """97218-⑤：请求存档 body 与 provider_calls.prompt_fingerprint 同源。"""
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    reg = tmp_path / "reg"
    reg.mkdir()
    with _trial_env():
        run_batch(
            [_spec(batch, "run-sync", keep)],
            output_root=root,
            id_scan_root=reg,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(9)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    arc_body = (
        root / "run-sync" / "request_archive" / "run-sync_SEED-000001_c01_request_body.txt"
    ).read_bytes()
    pc = json.loads(
        (root / "run-sync" / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert hashlib.sha256(arc_body).hexdigest() == pc["prompt_fingerprint"], (
        "同一渲染结果必须同时是请求存档字节与指纹输入（真实运行渲染路径，无手工锚）"
    )
