"""95938：零真实调用端到端验收——冻结任务清单→批量执行（替身）→故障注入→
恢复（零新调用）→校验（span 精确+待审标记+批级索引）→自动打包（SHA256SUMS 复验）。
另验 C1 历史失败与表头误配反例为调用前回归。"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)
from test_s2_pack_runner_94893 import _StubProvider  # noqa: E402

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.pack_recover import (  # noqa: E402
    restore_from_response,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    batch_intake_index,
    build_handover_package,
    run_batch,
)


def _setup(tmp_path: Path):
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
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


def test_e2e_frozen_batch_recover_package(tmp_path) -> None:
    sandbox, batch, keep, ok = _setup(tmp_path)
    specs = [
        TaskSpec(
            task_id="T1",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-e-t1",
            keep_chunks=keep,
            knowledge_point="kp1",
            est_input_tokens=15,
        ),
        TaskSpec(
            task_id="T2",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-e-t2",
            keep_chunks=keep,
            knowledge_point="kp2",
            est_input_tokens=15,
        ),
    ]
    root = tmp_path / "batchroot"
    # ① 批量执行（T1 成功 / T2 模拟响应后落盘前中断——stub 只给一份响应）
    with _trial_env():
        led = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_StubProvider([ok(1)]),
            pre_call_cap=100_000,
            est_verify=False,
        )
    assert led["tasks"]["T1"]["status"] == "DONE" and led["tasks"]["T1"]["accepted"] == 1
    # T2：模拟调用后/落盘前中断——改写账本为 CALLING（回退其已计 usage，
    # 使中断现场与"产物未落完"一致），清空其 run 目录并注入已保存完整响应
    led["tasks"]["T2"]["status"] = "CALLING"
    led["usage_total"] -= led["tasks"]["T2"].get("usage", 0)
    led["tasks"]["T2"].pop("usage", None)
    (root / "task_ledger.json").write_text(
        json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    run2 = root / "run-e-t2"
    if not run2.exists():
        run2.mkdir(parents=True)
    for f in run2.iterdir():  # 96730：请求档案为子目录，文件/目录分别清理
        shutil.rmtree(f) if f.is_dir() else f.unlink()
    call = {
        "batch_id": "T2",
        "run_id": "run-e-t2",
        "seed_id": "SEED-000001",
        "prompt_fingerprint": "x",
        "raw_response": ok(2),
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100},
    }
    (run2 / "provider_calls.jsonl").write_text(
        json.dumps(call, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    # ② 恢复：从已保存响应重建，零新调用
    with _trial_env():
        res = restore_from_response(specs[1], output_root=root, id_scan_root=sandbox)
    assert res["action"] == "RESTORED" and res["new_calls"] == 0 and res["accepted"] == 1
    # usage 一次计入：T1 15 + T2 恢复继承 100 = 115（非 15+15+100）
    led2 = json.loads((root / "task_ledger.json").read_text(encoding="utf-8"))
    assert led2["usage_total"] == 115, led2["usage_total"]  # T1 15 + 继承 100，恰一次
    assert led2["tasks"]["T2"]["status"] == "RESUMED_FROM_RESPONSE"
    # ③ span 精确匹配硬校验：恢复产物 spans 全在包内 doc_texts
    cands = [
        json.loads(x)
        for x in (run2 / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert cands and all(
        sp["span"]
        in "".join(
            c.text
            for c in next(
                c
                for c in S1BatchReader(
                    batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
                )
                .check()
                .selected
                if c.seed.seed_id == "SEED-000001"
            ).chunks
        )
        for sp in cands[0]["case"]["gold_spans"]
    )
    # ④ 批级索引：覆盖全部任务/请求/失败（目录级不冒充全批）
    idx = batch_intake_index(root)
    assert set(idx["tasks"]) == {"T1", "T2"}
    assert idx["usage_total_batch"] == 115
    assert len(idx["runs"]) >= 2  # 含恢复现场目录之外的两个 run
    assert any(r.get("retry_evidence") for r in idx["runs"])
    # ⑤ 自动交接包：SHA256SUMS 打包前复验通过 + 含批级索引与 manifest
    pkg = build_handover_package(root, dest_dir=tmp_path, name="e2e_handover")
    assert Path(pkg["package"]).exists() and len(pkg["sha256"]) == 64
    import zipfile

    with zipfile.ZipFile(pkg["package"]) as zf:
        names = zf.namelist()
    assert (
        "batch_intake_index.json" in names
        and "MANIFEST.json" in names
        and "SHA256SUMS.txt" in names
    )
    assert any(n.startswith("runs/run-e-t1/") for n in names)


# C1 历史失败与表头误配反例 → 调用前回归（真实批次，零调用）
@pytest.mark.skipif(
    not Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738/corpus.jsonl"
    ).exists(),
    reason="C1 实验批次不在本环境",
)
def test_c1_regression_as_preflight() -> None:
    """C1 两包（含历史失败源输入）经 v2 预检全过——输入缺陷在调用前被拦截或已修复。"""
    from openkb_eval.datasets.builder.s2_generate.evidence_units import _has_table_header

    exp = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738"
    )
    reader = S1BatchReader(batch_dir=exp, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
    for ctx in reader.check().selected:
        idx = build_evidence_unit_index(ctx)  # 预检含：邻接证明/断点/表格配套证明/同源
        for i in idx.values():
            for u in i.units:
                if u.is_table and not _has_table_header(u.text):
                    assert u.companion_unit_ids and u.companion_evidence, u.unit_id
