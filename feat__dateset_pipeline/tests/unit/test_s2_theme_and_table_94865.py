"""94865：出题目标边界 + 表格配套引用 + 短 ID 作用域回归。

一② 候选必须有目标（theme）证据支撑：仅引用带入速查表/限制上下文、未涉及
目标的题 THEME_VALIDATION_FAILED 拒收；限制/带入单元可参与（不简单禁止引用）。
一③ 表格：缺表头单元配套引用 doc 内输入序最近前置表头单元（真实原文单元）；
存在表格单元但全 doc 无表头 → ValueError（调用前拒绝，不无来源补文本）。
一④ 短 ID 以 (seed_id, short_id) 作用域解析（manifest seed_id + 解析消息标注）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_s2_evidence_units_source_consistency_93742 import (  # noqa: E402
    DOC,
    _ctx,
    _rec,
)
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    assign_short_ids,
    build_evidence_unit_index,
    render_units_block_short,
    short_id_manifest,
)
from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main  # noqa: E402


# ① 表格配套引用：同 doc 表头在前 chunk、数据行在后 chunk → 数据单元
#    companion 指向最近前置表头单元（真实原文单元，不补文本）。
def test_table_companion_links_header_unit() -> None:
    head = _rec("h", DOC, "| **列A** | **列B** |\n|---|---|", 0)
    # 续表依据：缺口（ts=40）+『（续）』标记行——continuation_marker 成立
    body = _rec("b", DOC, "（续）\n| 甲 | 1 |\n| 乙 | 2 |", 40)
    ctx = _ctx(DOC, [head, body])
    idx = build_evidence_unit_index(ctx)[DOC]
    head_units = [u for u in idx.units if u.is_table and "**列A**" in u.text]
    body_units = [u for u in idx.units if u.is_table and "**列A**" not in u.text]
    assert head_units and body_units
    for u in body_units:
        assert u.companion_unit_ids == [head_units[-1].unit_id], u.unit_id
        # 配套指向真实单元，text 不被改写（不无来源补文本）
        ref = idx.by_id(u.companion_unit_ids[0])
        assert ref is not None and "**列A**" in ref.text


# ② 表格无法完整解释 → 调用前拒绝：全 doc 表格单元无任何表头来源 → ValueError。
def test_table_without_any_header_rejected_preflight() -> None:
    only_rows = _rec("r", DOC, "| 甲 | 1 |\n| 乙 | 2 |", 0)
    with pytest.raises(ValueError, match="表格无法完整解释"):
        build_evidence_unit_index(_ctx(DOC, [only_rows]))


# ③ contextual 渲染段与 manifest role：带入上下文独立段 + role=contextual。
def test_contextual_render_and_role() -> None:
    theme = _rec("t", DOC, "主题 事实 句。", 0)
    header = _rec("h2", DOC, "| **快查表** | **定位** |\n|---|---|", 3)  # theme 后相接
    # 带入速查行在表头之后（有前置候选且列数一致=行结构证明成立）
    brought = _rec("q", DOC, "（续）\n| 速查行 | 快查值 |", 13)  # 续表标记=明确依据（列数仅辅助）
    ctx = _ctx(DOC, [theme, header, brought])  # 输入序：表头先于速查行
    idx = build_evidence_unit_index(ctx)
    sm = assign_short_ids(idx)
    block = render_units_block_short(idx, sm, None, {brought.chunk_id})
    assert "[BROUGHT-IN CONTEXT]" in block
    assert block.index("主题 事实 句。") < block.index("| 速查行 | 快查值 |")
    rows = short_id_manifest(idx, sm, None, seed_id="SEED-X", contextual_chunks={brought.chunk_id})
    roles = {r["short_id"]: r["role"] for r in rows}
    assert "contextual" in roles.values() and "theme" in roles.values()


# ④ THEME 目标证据支撑（端到端替身）：仅引用带入上下文单元 → THEME_VALIDATION_FAILED
#    拒收留痕；引用主题+带入混合 → 接受（限制/带入可参与，不简单禁止）。
def test_theme_boundary_e2e(tmp_path) -> None:
    sandbox = tmp_path / "pc"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    reader = S1BatchReader(
        batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    ctx0 = reader.check().selected[0]
    idx = build_evidence_unit_index(ctx0)
    doc = next(iter(idx))
    units = idx[doc].units
    theme_unit = next(u for u in units if not u.is_table)

    # 构造两个替身：A 仅引用"带入"单元（伪造 contextual chunk = theme 单元所在
    # chunk 被标 contextual → 该响应应 THEME 拒收）；B 引用同单元但 chunk 未标
    # contextual（正常接受，证明拒收来自边界而非其他校验）。
    def _stub(seed: str, unit) -> str:
        return json.dumps(
            {
                "status": "generated",
                "question": f"（替身）{seed}",
                "paraphrases": ["改写一", "改写二"],
                "difficulty": "medium",
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"point": unit.text[:12], "unit_id": unit.unit_id}],
            },
            ensure_ascii=False,
        )

    stub_all_contextual = sandbox / "stub_ctx.txt"
    stub_all_contextual.write_text(
        _stub("SEED-000001", theme_unit) + "\n", encoding="utf-8", newline="\n"
    )
    out1 = sandbox / "run_theme_reject"
    with _trial_env():
        rc = trial_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out1),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub_all_contextual),
                "--private-root",
                str(sandbox),
                "--run-id",
                "run-theme-rej-94865",
                "--evidence-units",
                "--seed-ids",
                "SEED-000001",
                "--contextual-chunks",
                theme_unit.chunk_id,
            ]
        )
    assert rc == 0
    fails = [
        json.loads(x)
        for x in (out1 / "generation_failures.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(f["code"] == "THEME_VALIDATION_FAILED" for f in fails), fails
    assert not (out1 / "candidates.jsonl").read_text(encoding="utf-8").strip()

    stub_normal = sandbox / "stub_norm.txt"
    stub_normal.write_text(_stub("SEED-000001", theme_unit) + "\n", encoding="utf-8", newline="\n")
    out2 = sandbox / "run_theme_ok"
    with _trial_env():
        rc2 = trial_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out2),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub_normal),
                "--private-root",
                str(sandbox),
                "--run-id",
                "run-theme-ok-94865",
                "--evidence-units",
                "--seed-ids",
                "SEED-000001",
            ]
        )
    assert rc2 == 0
    cands = (out2 / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(cands) == 1  # 未标 contextual → 正常接受（限制/带入可参与不误伤）


# ⑤ 短 ID 作用域：多 seed 运行 manifest 含 (seed_id, short_id) 且解析层消息
#    标注作用域（_parse_units_output seed_id 参数）。
def test_short_id_scope_in_parse_message() -> None:
    from openkb_eval.datasets.builder.s2_generate.generate import _parse_units_output

    ctx = _ctx(DOC, [_rec("s1", DOC, "作用域 句 一。 作用域 句 二。", 0)])
    idx = build_evidence_unit_index(ctx)
    failure = _parse_units_output("{not-json", idx, seed_id="SEED-94865")
    assert hasattr(failure, "code")
    assert "SEED-94865" in failure.message and "(seed_id, short_id)" in failure.message


# ⑥ 94871-② 证明式配套：最近前置表头仅是候选——列数不一致且链断（缺口）→
#    无任何证明 → 调用前拒绝（不猜表头）；连续窗口链成立但列数不一致 →
#    adjacency_chain 证明配套成立并登记 companion_evidence。
def test_companion_requires_proof() -> None:
    header = _rec("h9", DOC, "| **甲列** | **乙列** |\n|---|---|", 0)  # 2 列
    gap_rows = _rec("g9", DOC, "| 单列数据 |", 40)  # 缺口（ts=40）且 1 列：无证明
    with pytest.raises(ValueError, match="表格归属歧义"):
        build_evidence_unit_index(_ctx(DOC, [header, gap_rows]))


# ⑦ 94871-② 真实数据链证明正例：B-2026-11-25 连续窗口 chunk 上的缺表头表格
#    单元经 adjacency_chain/columns_match 证明配套（C1 两包核对的单测化）。
@pytest.mark.skipif(
    not Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738/corpus.jsonl"
    ).exists(),
    reason="C1 实验批次不在本环境",
)
def test_companion_proof_on_real_c1_pack() -> None:
    from openkb_eval.datasets.builder.s2_generate.evidence_units import _has_table_header
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    exp = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738"
    )
    reader = S1BatchReader(batch_dir=exp, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
    for ctx in reader.check().selected:  # C0002 与 C0003 两包
        idx = build_evidence_unit_index(ctx)  # 预检通过（含证明式配套）
        missing = [
            u for i in idx.values() for u in i.units if u.is_table and not _has_table_header(u.text)
        ]
        for u in missing:
            assert u.companion_unit_ids, f"{u.unit_id} 缺表头且无配套"
            assert u.companion_evidence, f"{u.unit_id} 配套无证明"
