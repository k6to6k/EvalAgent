"""95921-②：cap 前瞻性检查——下一请求预计消耗纳入 cap 判定（请求前，非事后）。"""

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

from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


def test_cap_lookahead_blocks_before_request(tmp_path) -> None:
    """累计+下一任务预估 ≥ cap → 该任务不发请求（BUDGET_STOPPED_LOOKAHEAD）。

    场景：任务 A 已耗 30（实际 usage）；任务 B 预估 25（spec.est_input）；
    cap=50 → 30+25=55 ≥ 50 → B 不调用。旧实现仅在 30≥50 时才停（会放行 B，
    花掉 25 后总 55 超 cap）——前瞻性修正后 B 事前被停。
    """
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
    ok = json.dumps(
        {
            "status": "generated",
            "question": "任务A？",
            "paraphrases": ["一", "二"],
            "difficulty": "medium",
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [{"point": unit.text[:12], "unit_id": unit.unit_id}],
        },
        ensure_ascii=False,
    )
    specs = [
        TaskSpec(
            task_id="A",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-la",
            keep_chunks=keep,
            est_input_tokens=15,
        ),
        TaskSpec(
            task_id="B",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-lb",
            keep_chunks=keep,
            est_input_tokens=25,
        ),
    ]
    root = tmp_path / "batch"
    with _trial_env():
        led = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([ok, ok]),
            pre_call_cap=4500,
            est_verify=False,
        )
    # 95938：预算=累计+预估输入+输出上限 4096+余量——cap 4500 足够两任务执行
    assert led["tasks"]["A"]["status"] == "DONE" and led["tasks"]["A"]["usage"] == 15
    assert led["tasks"]["B"]["status"] == "DONE"
    assert led["usage_total"] == 30
    # 小 cap（100）：A 前瞻 0+15+4096+1 ≥ 100 → 请求前停止，零调用
    specs2 = [
        TaskSpec(
            task_id="C",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-lc",
            keep_chunks=keep,
            est_input_tokens=25,
        )
    ]
    root2 = tmp_path / "batch2"
    with _trial_env():
        led2 = run_batch(
            specs2,
            output_root=root2,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([]),
            pre_call_cap=100,
            est_verify=False,
        )
    assert led2["tasks"]["C"]["status"] == "BUDGET_STOPPED_LOOKAHEAD"
    assert "输出上限" in led2["tasks"]["C"].get("note", "")
    assert led2["usage_total"] == 0  # C 未调用
