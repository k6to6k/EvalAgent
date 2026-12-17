"""96642-④：S3 集中复核已证实问题接入回归。

- 复合 fact 与原子 fact 并存（0014 模式）：quality_report 确定性提示
  compound_fact_redundancy_hint——复合句与其子句同时作为要点（重复计分风险）；
- 历史文件改写注入『现行』（0014 模式）：paraphrase_current_wording_hint——
  题面/改写含令号/文号/年份等历史锚时，改写出现『现行』提示（无独立
  有效性证据不得声明现行有效）；
- 分类主体集合扩大（0018 模式）：主体集合等价属语义判断——保留
  needs_semantic_review 提示 subject_set_equivalence_hint，不靠词面相同
  宣称解决（确定性层不判定）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    S1BatchReader,
)
from openkb_eval.datasets.builder.s2_generate.pack_runner import (  # noqa: E402
    TaskSpec,
    quality_report,
    run_batch,
)


def _ctx(tmp_path):
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    ctx = (
        S1BatchReader(batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
        .check()
        .selected[0]
    )
    return sandbox, batch, ctx


def _resp(unit_ids, texts, question, paraphrases):
    return json.dumps(
        {
            "status": "generated",
            "question": question,
            "paraphrases": paraphrases,
            "difficulty": "medium",
            "evidence_unit_ids": list(dict.fromkeys(unit_ids)),
            "answer_points": [
                {"point": t, "unit_id": uid} for uid, t in zip(unit_ids, texts, strict=True)
            ],
        },
        ensure_ascii=False,
    )


class _Stub:
    def __init__(self, payload):
        self.payload = payload

    def complete(self, prompt, *, model, temperature, seed):
        return self.payload


def test_compound_fact_redundancy_and_current_wording_hints(tmp_path) -> None:
    sandbox, batch, ctx = _ctx(tmp_path)
    keep = [c.chunk_id for c in ctx.chunks]
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index,
    )

    unit = next(
        u for i in build_evidence_unit_index(ctx).values() for u in i.units if not u.is_table
    )
    # 0014 模式：复合句 + 两个子句并存；改写含『现行』
    compound = "经核实身份信息及购票信息后应当免费挂失补办"
    sub1 = "经核实身份信息及购票信息后"
    sub2 = "应当免费挂失补办"
    payload = _resp(
        [unit.unit_id, unit.unit_id, unit.unit_id],
        [compound, sub1, sub2],
        "根据交通运输部令2022年第39号办法第十五条，遗失车票如何处理？",
        ["现行办法下遗失车票怎么办？", "按2023年施行规定丢失车票怎么补？"],
    )
    out = tmp_path / "out"
    with _trial_env():
        run_batch(
            [
                TaskSpec(
                    task_id="T",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-s3r",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP（据交通运输部令2022年第39号）",
                    angle="历史文件口径",
                )
            ],
            output_root=out,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Stub(payload),
            pre_call_cap=99_999,
            est_verify=False,
        )
    qr = quality_report(
        out / "run-s3r",
        task={"knowledge_point": "KP（据交通运输部令2022年第39号）", "angle": "历史文件口径"},
    )
    hints = {i["issue"] for i in qr["needs_semantic_review"]}
    assert "compound_fact_redundancy_hint" in hints, "复合句与子句并存须提示（0014 模式）"
    assert "paraphrase_current_wording_hint" in hints, "历史文件改写含『现行』须提示（0014 模式）"
    # 清理后（仅原子要点、无现行）不再命中
    payload_clean = _resp(
        [unit.unit_id, unit.unit_id],
        [sub1, sub2],
        "根据交通运输部令2022年第39号办法第十五条，遗失车票如何处理？",
        ["按2023年施行规定丢失车票怎么补？", "依据2022年第39号令车票遗失怎么办？"],
    )
    out2 = tmp_path / "out2"
    with _trial_env():
        run_batch(
            [
                TaskSpec(
                    task_id="T2",
                    batch_dir=batch,
                    seed_id="SEED-000001",
                    run_id="run-s3r2",
                    keep_chunks=keep,
                    est_input_tokens=15,
                    knowledge_point="KP（据交通运输部令2022年第39号）",
                    angle="历史文件口径",
                )
            ],
            output_root=out2,
            id_scan_root=sandbox,
            declare_new_registry="test fixture: fresh registry (97218-②)",
            provider=_Stub(payload_clean),
            pre_call_cap=99_999,
            est_verify=False,
        )
    qr2 = quality_report(
        out2 / "run-s3r2",
        task={"knowledge_point": "KP（据交通运输部令2022年第39号）", "angle": "历史文件口径"},
    )
    hints2 = {i["issue"] for i in qr2["needs_semantic_review"]}
    assert "compound_fact_redundancy_hint" not in hints2
    assert "paraphrase_current_wording_hint" not in hints2


def test_real_0014_r1_shows_both_hints() -> None:
    """真实 96423 run（0014 r1）命中两条提示——旧问题在新回归下可见。"""
    import pytest

    run = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/"
        "batch_96423_approved/run-96423-MO-N1"
    )
    if not run.exists():
        pytest.skip("96423 真实 run 不在本环境")
    qr = quality_report(
        run,
        task={
            "knowledge_point": "车票实名制第十五条",
            "angle": "据交通运输部令2022年第39号——历史文件口径",
        },
    )
    hints = {i["issue"] for i in qr["needs_semantic_review"]}
    assert "compound_fact_redundancy_hint" in hints
    assert "paraphrase_current_wording_hint" in hints
