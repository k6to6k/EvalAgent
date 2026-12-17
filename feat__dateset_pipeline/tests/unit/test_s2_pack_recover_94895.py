"""94895：③响应恢复故障注入 + ④预算跨任务累计/恢复继承。"""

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

from openkb_eval.datasets.builder.s2_generate.pack_recover import (  # noqa: E402
    restore_from_response,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


def _setup(tmp_path: Path):
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    reader = S1BatchReader(
        batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    ctx = reader.check().selected[0]
    idx = build_evidence_unit_index(ctx)
    unit = next(u for i in idx.values() for u in i.units if not u.is_table)
    keep = [c.chunk_id for c in ctx.chunks]

    def ok(i: int) -> str:
        return json.dumps(
            {
                "status": "generated",
                "question": f"任务{i}的约定？",
                "paraphrases": ["一", "二"],
                "difficulty": "medium",
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"point": unit.text[:12], "unit_id": unit.unit_id}],
            },
            ensure_ascii=False,
        )

    return sandbox, batch, keep, ok


# ③ 故障注入：收到响应后、候选落盘前中断 → 恢复重建，新增调用 0
def test_restore_from_complete_response_zero_calls(tmp_path) -> None:
    sandbox, batch, keep, ok = _setup(tmp_path)
    spec = TaskSpec(
        task_id="TX",
        batch_dir=batch,
        seed_id="SEED-000001",
        run_id="run-tx",
        keep_chunks=keep,
        knowledge_point="kp",
        angle="a",
    )
    root = tmp_path / "batchx"
    root.mkdir()
    # 故障注入：手工构造「已保存完整响应但无 candidates」的 run 目录 + CALLING 账本
    run_dir = root / "run-tx"
    run_dir.mkdir()
    call = {
        "batch_id": "TX",
        "run_id": "run-tx",
        "seed_id": "SEED-000001",
        "prompt_fingerprint": "x",
        "raw_response": ok(1),
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }
    (run_dir / "provider_calls.jsonl").write_text(
        json.dumps(call, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    ledger = {
        "tasks": {
            "TX": {
                "status": "CALLING",
                "run_id": "run-tx",
                "usage_total": 0,
                "knowledge_point": "kp",
                "angle": "a",
                "manual": True,
                "manual_reason": "r",
            }
        },
        "usage_total": 0,
    }
    (root / "task_ledger.json").write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
    )
    with _trial_env():
        res = restore_from_response(spec, output_root=root, id_scan_root=sandbox)
    assert res["action"] == "RESTORED", res
    assert res["new_calls"] == 0  # 关键：零新增 provider 调用
    assert res["replayed"] == 1
    assert res["inherited_usage"] == 120
    # 产物实际重建（候选落盘）
    cands = (root / "run-tx" / "candidates.jsonl").read_text(encoding="utf-8").strip()
    assert cands
    # 原中断现场留证
    assert (root / "run-tx_interrupted_evidence" / "provider_calls.jsonl").exists()
    # 账本
    led = json.loads((root / "task_ledger.json").read_text(encoding="utf-8"))
    assert led["tasks"]["TX"]["status"] == "RESUMED_FROM_RESPONSE"
    assert led["usage_total"] == 120  # 继承计入批累计（一次）


# ③ 不完整响应 → 暂停不盲重试
def test_restore_pauses_on_incomplete(tmp_path) -> None:
    sandbox, batch, keep, _ok = _setup(tmp_path)
    spec = TaskSpec(
        task_id="TY", batch_dir=batch, seed_id="SEED-000001", run_id="run-ty", keep_chunks=keep
    )
    root = tmp_path / "batchy"
    run_dir = root / "run-ty"
    run_dir.mkdir(parents=True)
    # 缺 finish_reason/usage
    (run_dir / "provider_calls.jsonl").write_text(
        json.dumps({"raw_response": "partial"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    res = restore_from_response(spec, output_root=root, id_scan_root=sandbox)
    assert res["action"] == "PAUSE" and res["new_calls"] == 0
    assert not (root / "run-ty" / "candidates.jsonl").exists()


# ④ 预算跨任务累计 + 恢复继承：两任务各 15 tok，重跑不重置
def test_budget_accumulates_across_tasks_and_restarts(tmp_path) -> None:
    sandbox, batch, keep, ok = _setup(tmp_path)
    specs = [
        TaskSpec(
            task_id="A",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-a",
            keep_chunks=keep,
            est_input_tokens=25,  # 97200-Q3：预算上限下 est 缺失/0 被调用前拒绝——夹具补估算
        ),
        TaskSpec(
            task_id="B",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-b",
            keep_chunks=keep,
            est_input_tokens=25,
        ),
    ]
    root = tmp_path / "batchz"
    stub = _StubProvider([ok(1), ok(2)])
    with _trial_env():
        led1 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert led1["usage_total"] == 30  # 2 任务 × 15
    # 重启（新 provider 实例）：DONE 跳过、累计继承不重置
    # 96230：重启调用同样需执行配置模型名（stub-model）
    stub2 = _StubProvider([])
    with _trial_env():
        led2 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=stub2,
            pre_call_cap=10_000,
            est_verify=False,
        )
    assert stub2.calls == 0
    assert led2["usage_total"] == 30
    # cap 介于中间：25 → 两任务已耗 30 ≥ 25 → 若有第三个新任务应 BUDGET_STOPPED
    specs3 = specs + [
        TaskSpec(
            task_id="C",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-c",
            keep_chunks=keep,
            est_input_tokens=25,
        )
    ]
    with _trial_env():
        led3 = run_batch(
            specs3,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([ok(3)]),
            pre_call_cap=25,
            est_verify=False,
        )
    assert led3["tasks"]["C"]["status"] == "BUDGET_STOPPED"
    assert led3["usage_total"] == 30  # 不变（C 未调用）
