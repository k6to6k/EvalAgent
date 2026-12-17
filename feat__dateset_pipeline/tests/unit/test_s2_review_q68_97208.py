"""97208：Q6 CALLING 残留 / Q7 统一 usage 认定 / Q8 恢复后全账本结算回归。

- Q6：进程在 CALLING 落账后被强制终止（无 except）→ 重启 run_batch 先持久化转
  UNKNOWN、结算已有调用证据、未知占用保留（est+4096+5%）、provider 新增调用 0；
  不把 CALLING 当 PENDING 重发。
- Q7：唯一认定规则 _usage_total_value——total 合法数值直接采信（含合法 0）；
  缺失/None/非法（负数/字符串/bool）由 prompt+completion 推导并计 calls_derived；
  两分量不可得→保守 unknown；批级索引与结算同一入口；重算不吞 unknown 标记。
- Q8：complete_from_disk 后全账本统一幂等结算（settle_ledger_usage 重算全部任务，
  不只累加已有 entry 值）；多 UNKNOWN/CALLING 混合+已知/未知+重复恢复不漏计不
  双计；恢复留痕（recovery_note/crash_recovery_note）不被普通结算覆盖。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import _make_private_batch, _trial_env  # noqa: E402
from test_s2_pack_runner_94893 import _ok_stub, _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    _usage_total_value,
    batch_intake_index,
    resolve_unknown_task,
    run_batch,
    settle_ledger_usage,
    settle_task_usage_from_disk,
)


def _batch(tmp_path: Path) -> tuple[Path, list[str]]:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    return batch, ["ins-prodA-terms-v1#c1"]


def _spec(batch: Path, tid: str, run_id: str, keep: list[str], est: int = 25) -> object:
    from openkb_eval.datasets.builder.s2_generate.pack_runner import TaskSpec

    return TaskSpec(
        task_id=tid,
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id=run_id,
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
        est_input_tokens=est,
    )


# ---------------------------------------------------------------------------
# Q6：CALLING 残留（模拟强杀：不进入任何 except 路径，直接写账本）
# ---------------------------------------------------------------------------


def test_q6_calling_residue_becomes_unknown_zero_calls(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    # 预置：上次进程在 CALLING 落账后立即被 kill（盘面无任何调用证据）
    ledger_path = root / "task_ledger.json"
    root.mkdir(parents=True)
    ledger_path.write_text(
        json.dumps(
            {
                "usage_total": 0,
                "tasks": {"K": {"status": "CALLING", "run_id": "run-k", "usage_total": 0}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    stub = _StubProvider([_ok_stub(1)])
    with _trial_env():
        led = run_batch(
            [_spec(batch, "K", "run-k", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=99_999,
            est_verify=False,
        )
    e = led["tasks"]["K"]
    assert e["status"] == "UNKNOWN", e  # 不当 PENDING 重发
    assert stub.calls == 0, "CALLING 残留重启必须零新增调用"
    assert "97208-Q6" in e["crash_recovery_note"]
    # 已发送未返回 → 未知用量占用保留（est+4096+5%）
    assert e["est_reserved"] == 25 + 2048 + 2, e["est_reserved"]

    # 带残迹变体：盘面已有 unknown 行（响应未返回即被杀）
    root2 = tmp_path / "root2"
    root2.mkdir()
    (root2 / "run-k2").mkdir()
    (root2 / "run-k2" / "provider_calls.jsonl").write_text(
        json.dumps({"raw_response": None, "usage": None}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    lp2 = root2 / "task_ledger.json"
    lp2.write_text(
        json.dumps(
            {"usage_total": 0, "tasks": {"K2": {"status": "CALLING", "run_id": "run-k2"}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    stub2 = _StubProvider([_ok_stub(2)])
    with _trial_env():
        led2 = run_batch(
            [_spec(batch, "K2", "run-k2", keep)],
            output_root=root2,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub2,
            pre_call_cap=99_999,
            est_verify=False,
        )
    e2 = led2["tasks"]["K2"]
    assert e2["status"] == "UNKNOWN" and stub2.calls == 0
    assert e2["calls_usage_unknown"] == 1 and e2["usage"] == 0
    assert e2["est_reserved"] == 25 + 2048 + 2
    assert led2["usage_total"] == 0  # unknown 不入 known


# ---------------------------------------------------------------------------
# Q7：唯一认定规则
# ---------------------------------------------------------------------------


def test_q7_usage_recognition_matrix() -> None:
    cases = [
        # (usage 值, 期望 total 或 None, 期望来源)
        ({"total_tokens": 3096, "prompt_tokens": 2732, "completion_tokens": 364}, 3096, None),
        ({"total_tokens": 0}, 0, None),  # 合法 0 入账
        (
            {"prompt_tokens": 100, "completion_tokens": 40},
            140,
            "derived_from_prompt_plus_completion",
        ),
        (
            {"total_tokens": None, "prompt_tokens": 7, "completion_tokens": 3},
            10,
            "derived_from_prompt_plus_completion",
        ),
        ({"total_tokens": -5}, None, "invalid_total:-5"),  # 非法负数→保守 unknown+原值留痕
        ({"total_tokens": "3096"}, None, "invalid_total:'3096'"),  # 字符串非法
        ({"total_tokens": True}, None, "invalid_total:True"),  # bool 非法
        ({"total_tokens": None}, None, None),  # 缺失（无原值可留痕，保守 unknown）
        ("garbage", None, None),  # usage 非 dict
    ]
    for usage, expect, source in cases:
        rec = {"usage": usage}
        got, src = _usage_total_value(rec)
        assert got == expect, (usage, got, expect)
        assert src == source, (usage, src)


def test_q7_invalid_totals_preserved_in_settlement(tmp_path) -> None:
    """97213：非法 total 不静默修正——结算留 usage_invalid_calls 与原值样例。"""
    run_dir = tmp_path / "run-inv"
    run_dir.mkdir()
    (run_dir / "provider_calls.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"usage": {"total_tokens": "abc"}}, ensure_ascii=False),
                json.dumps({"usage": {"total_tokens": -3}}, ensure_ascii=False),
                json.dumps({"usage": {"total_tokens": 100}}, ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    s = settle_task_usage_from_disk(run_dir)
    assert s["known_usage"] == 100 and s["calls_unknown"] == 2
    assert s["usage_invalid_calls"] == 2
    assert "invalid_total:'abc'" in s["usage_invalid_samples"][0]
    assert "invalid_total:-3" in s["usage_invalid_samples"][1]


def test_q7_unknown_flag_survives_recompute(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    run_dir = root / "run-u"
    run_dir.mkdir(parents=True)
    (run_dir / "provider_calls.jsonl").write_text(
        json.dumps({"raw_response": "partial", "usage": None}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    lp = root / "task_ledger.json"
    lp.write_text(
        json.dumps(
            {"usage_total": 0, "tasks": {"U": {"status": "UNKNOWN", "run_id": "run-u"}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    s1 = settle_ledger_usage(root)
    s2 = settle_ledger_usage(root)
    assert s1["per_task"]["U"]["calls_usage_unknown"] == 1
    assert s2["per_task"]["U"]["calls_usage_unknown"] == 1, "重算不吞 unknown 标记"
    assert s1["usage_total"] == s2["usage_total"] == 0


def test_q7_batch_index_uses_same_rule(tmp_path) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    with _trial_env():
        run_batch(
            [_spec(batch, "T", "run-qi", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    idx = batch_intake_index(root)
    (run_entry,) = idx["runs"]
    settled = settle_task_usage_from_disk(root / "run-qi")
    assert run_entry["usage_known_sum"] == settled["known_usage"]
    assert run_entry["requests_usage_unknown"] == settled["calls_unknown"]


# ---------------------------------------------------------------------------
# Q8：恢复后全账本统一结算
# ---------------------------------------------------------------------------


def test_q8_complete_from_disk_settles_whole_ledger(tmp_path, monkeypatch) -> None:
    batch, keep = _batch(tmp_path)
    root = tmp_path / "root"
    from openkb_eval.datasets.builder.s2_generate.generate import GenerationPipeline

    orig = GenerationPipeline._write_outputs

    def _write_then_raise(self, result):  # noqa: ANN001
        orig(self, result)
        raise OSError("post-write crash (97208)")

    monkeypatch.setattr(GenerationPipeline, "_write_outputs", _write_then_raise)
    # 任务 A：落盘异常 → UNKNOWN（盘面 known 15）；任务 B：CALLING 强杀残留（无证据）
    with _trial_env():
        led = run_batch(
            [_spec(batch, "A", "run-a", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([_ok_stub(1)]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["tasks"]["A"]["status"] == "UNKNOWN" and led["usage_total"] == 15
    root.joinpath("task_ledger.json").write_text(
        json.dumps(
            {
                "usage_total": 15,
                "tasks": {
                    "A": {"status": "UNKNOWN", "run_id": "run-a", "usage": 15},
                    "B": {"status": "CALLING", "run_id": "run-b"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # CALLING 残留 B 先经重启转 UNKNOWN（占用预留）——本轮用 resolve 前先重启
    with _trial_env():
        led2 = run_batch(
            [_spec(batch, "B", "run-b", keep)],
            output_root=root,
            id_scan_root=tmp_path,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([]),
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led2["tasks"]["B"]["status"] == "UNKNOWN"
    assert led2["tasks"]["B"]["est_reserved"] == 25 + 2048 + 2
    monkeypatch.undo()

    # A complete_from_disk → DONE；结算走统一入口：全账本重算（usage_total 只含 A 的 15；
    # B 无调用证据仍保留预留），A 的 recovery_note 不被覆盖
    r = resolve_unknown_task(root, "A", "complete_from_disk")
    assert r["resolved"] and r["status"] == "DONE"
    ledger = json.loads((root / "task_ledger.json").read_text(encoding="utf-8"))
    assert ledger["usage_total"] == 15, ledger["usage_total"]  # 不双计
    assert ledger["tasks"]["A"]["recovery_note"].startswith("完整响应恢复产物在位")
    assert "97208-Q6" in ledger["tasks"]["B"]["crash_recovery_note"], "恢复留痕不被覆盖"
    assert ledger["tasks"]["B"]["est_reserved"] == 25 + 2048 + 2
    # 重复处置/结算幂等：再结算两次总量不变
    s1 = settle_ledger_usage(root)
    s2 = settle_ledger_usage(root)
    assert s1["usage_total"] == s2["usage_total"] == 15

    # B 无 candidates → complete_from_disk 拒绝（继续暂停）
    r2 = resolve_unknown_task(root, "B", "complete_from_disk")
    assert not r2["resolved"]
    r3 = resolve_unknown_task(root, "B", "fail")
    assert r3["resolved"] and r3["status"] == "FAILED"
    ledger = json.loads((root / "task_ledger.json").read_text(encoding="utf-8"))
    assert ledger["tasks"]["B"]["est_reserved"] == 25 + 2048 + 2, "fail 后未知占用仍保留"
    assert "crash_recovery_note" in ledger["tasks"]["B"], "fail 结算不清除恢复留痕"
