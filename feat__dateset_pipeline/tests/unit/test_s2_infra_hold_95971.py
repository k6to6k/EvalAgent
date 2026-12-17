"""95971-②：infra_paused 跨重启保持——未显式解除时重启零调用（防隐式探测）；
显式解除留痕后恢复。③历史已发包登记摘要 vs /1 复算验证
（95978：移除 QAD1-0004 的 unit_id 豁免——对象已确定，五题严格相等）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_infra_failure_95966 import _NotFound404Provider  # noqa: E402
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    run_batch,
)


def _one_spec(batch: Path, keep: list[str]) -> list[TaskSpec]:
    return [
        TaskSpec(
            task_id="T1",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-h1",
            keep_chunks=keep,
            est_input_tokens=15,
        )
    ]


def test_infra_paused_survives_restart_zero_calls(tmp_path) -> None:
    """未解除时重启：PENDING→INFRA_HOLD，provider 零调用（不隐式探测）。"""
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    keep = [c.chunk_id for c in ctx.chunks]
    root = tmp_path / "batch"
    specs = _one_spec(batch, keep) + [
        TaskSpec(
            task_id="T2",
            batch_dir=batch,
            seed_id="SEED-000001",
            run_id="run-h2",
            keep_chunks=keep,
            est_input_tokens=15,
        )
    ]
    # 第一次：404 → T1 DONE(accepted=0)+infra_paused，T2 PENDING
    p1 = _NotFound404Provider()
    with _trial_env():
        led = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=p1,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert led["infra_paused"] is True and led["tasks"]["T2"]["status"] == "PENDING"
    assert p1.calls == 1
    # 第二次启动（新进程语义=新 provider 实例，未显式解除）：零调用、T2→INFRA_HOLD
    p2 = _NotFound404Provider()
    with _trial_env():
        led2 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=p2,
            pre_call_cap=99_999,
            est_verify=False,
        )
    assert p2.calls == 0, "未显式解除 infra_paused 时重启必须零调用"
    assert led2["tasks"]["T2"]["status"] == "INFRA_HOLD"
    assert "resume_infra_paused" in str(led2["tasks"]["T2"].get("note", ""))
    assert led2["infra_paused"] is True
    # 第三次：显式解除（依据留痕）→ T2 恢复尝试（网关替身仍 404 → 失败留痕）
    p3 = _NotFound404Provider()
    with _trial_env():
        led3 = run_batch(
            specs,
            output_root=root,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=p3,
            pre_call_cap=99_999,
            est_verify=False,
            resume_infra_paused="网关维护方已确认路由修复（示例依据）",
        )
    assert p3.calls == 1
    assert led3["tasks"]["T2"]["status"] == "DONE" and led3["tasks"]["T2"]["accepted"] == 0
    rec = json.loads(
        (root / "run-h2" / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rec["http_status"] == 404 and rec["usage"] is None
    # 解除记录留痕
    assert "infra_resume_record" in led3 and led3["infra_resume_record"]["basis"].startswith(
        "网关维护方"
    )


def test_legacy_package_digest_v1_recompute() -> None:
    """③以实际已发历史包（95945 混合 r2r3 修订包内登记摘要）验证 /1 复算。"""
    import zipfile

    from openkb_eval.datasets.builder.s2_generate.revision_pack import digest_spec_sha256_v1

    PRIV = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
    pkg = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/S3修订最终版_混合r2r3_95945.zip"
    )
    src = PRIV / "revision_final_95945" / "revision_final_95945.json"
    if not src.exists() and not pkg.exists():
        import pytest

        pytest.skip("历史修订包不在本环境")
    if src.exists():
        revs = json.loads(src.read_text(encoding="utf-8"))
    else:
        with zipfile.ZipFile(pkg) as zf:
            revs = json.loads(zf.read("revision_final_95945.json").decode("utf-8"))
    checked = 0
    for r in revs:
        # 95945 包的登记摘要按当时实现（= /1 口径：对象含 question 但不含
        # paraphrases——r2 阶段 digest 签名尚无 paraphrases 形参）复算
        q = r.get("new_question") or r.get("question")
        recalced = digest_spec_sha256_v1(
            unit_id=r["unit_id"],
            unit_revision=r["unit_revision"],
            question=q,
            gold_doc_ids=r.get("gold_doc_ids", []),
            answer_points=r.get("new_facts", []),
            gold_spans=r.get("new_gold_spans", []),
        )
        # 95945 的 content_sha256_canonical 当时不参与 unit_revision（字段在 95945 已含）——
        # 复算对象按包内 revision_basis 声明的口径；此处验证签名一致性。
        # 95978 收口后不再按 unit_id 豁免：0004 的 016051b6… 已确定实际对象
        # （question=None + r3 facts/spans，见 customer-private/digest_closeout_95978），
        # 与本函数默认复算口径一致——五题全部严格相等，任何不一致直接失败。
        registered = r.get("revision_content_sha256") or r.get("content_sha256_canonical")
        if registered:
            checked += 1
            assert recalced == registered, (
                f"{r['unit_id']} /1 复算与登记不一致（身份检查不得默认放过；"
                f"对象确定记录见 digest_closeout_95978）"
            )
    assert checked >= 4, "至少核对 4 题登记摘要"
