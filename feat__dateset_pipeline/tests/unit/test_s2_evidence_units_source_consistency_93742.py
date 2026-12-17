"""93742：证据单元来源定位 v2 回归——真实重叠/无重叠相邻/非连续缺口/表格跨界/
预检拒绝/限制性上下文标识/同源校验；C1 失败场景（跨界单元不在 doc_texts）不再出现。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    RESTRICTIONS_BLOCK_HEADER,
    assign_short_ids,
    build_evidence_unit_index,
    render_units_block_short,
    short_id_manifest,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import (  # noqa: E402
    SeedContext,
)
from openkb_eval.datasets.builder.s2_generate.s1_contract import (  # noqa: E402
    S1ChunkRecord,
    S1SeedRecord,
)

sys.path.insert(0, "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")


def _rec(cid: str, doc: str, text: str, ts: int) -> S1ChunkRecord:
    toks = text.split()
    return S1ChunkRecord(
        chunk_id=f"{doc}#{cid}",
        doc_id=doc,
        text=text,
        domain="insurance",
        lang="zh",
        track="PRIVATE",
        scenario="same_domain",
        target_datasets=["QA-D1"],
        entity_list=[],
        quality_score=0.9,
        provenance={
            "kind": "authorized_private",
            "source_url": "internal://fixture/93742",
            "license": "INTERNAL",
            "license_verified": False,
            "authorization_ref": "TEAM-LEAD-APPROVED",
            "classification": "synthetic",
            "snapshot_at": "2026-11-18T00:00:00Z",
            "content_sha256": "a" * 64,
        },
        token_start=ts,
        token_end=ts + len(toks),
        token_len=len(toks),
        content_sha256="a" * 64,
        text_sha256="b" * 64,
    )


def _ctx(doc: str, recs: list[S1ChunkRecord]) -> SeedContext:
    seed = S1SeedRecord(
        seed_id="SEED-93742",
        chunk_ids=[r.chunk_id for r in recs],
        domain="insurance",
        track="PRIVATE",
        target_datasets=["QA-D1"],
        scenario="same_domain",
        quality_score=0.9,
        sampled_at="2026-11-18T00:00:00Z",
    )
    return SeedContext(seed=seed, chunks=recs, doc_ids=[doc])


DOC = "ins-src-93742"


# ① 真实重叠相邻：元数据声称重叠且逐 token 核对一致 → 邻接成立；
#    cur 头部重叠区内完整单元跳过（不重复出单元）；单元不跨 chunk。
def test_true_overlap_adjacent_dedup() -> None:
    t1 = "甲条款 内容 一。 乙条款 内容 二。"
    t2 = "内容 一。 乙条款 内容 二。 丙条款 内容 三。"
    # t1 tokens: [甲条款,内容,一。,乙条款,内容,二。]（te=6）；t2 ts=1 → 重叠 5 token
    ctx = _ctx(DOC, [_rec("c1", DOC, t1, 0), _rec("c2", DOC, t2, 1)])
    idx = build_evidence_unit_index(ctx)[DOC]
    texts = [u.text for u in idx.units]
    # 单元 text 为 chunk 逐字切片（句间空格原样保留，与 93668 口径一致）
    assert texts == ["甲条款 内容 一。", " 乙条款 内容 二。", " 丙条款 内容 三。"]
    # 重叠区两句在 c2 侧被跳过——全文各出现一次（无重复单元）
    assert len(texts) == 3
    # 单元不跨 chunk：text 恒为所属 chunk 切片
    chunk_map = {r.chunk_id: r.text for r in ctx.chunks}
    for u in idx.units:
        assert chunk_map[u.chunk_id][u.char_start : u.char_end] == u.text
        assert u.text in ctx.doc_texts[DOC]


# ② 无重叠相邻（token 恰好相接）与 ③ 非连续缺口（c52→c71、c1→c13 型）：
#    一律断点——逐 chunk 切分，绝不跨缺口聚合成同一证据单元。
def test_adjacent_no_overlap_and_subset_gap_breakpoints() -> None:
    a = _rec("a", DOC, "前段 第一 句。 前段 第二 句。", 0)  # te=6
    b = _rec("b", DOC, "后段 第一 句。 后段 第二 句。", 6)  # 相接（无重叠）
    c = _rec("c", DOC, "缺口后 第一 句。 缺口后 第二 句。", 40)  # 大缺口
    ctx = _ctx(DOC, [a, b, c])
    idx = build_evidence_unit_index(ctx)[DOC]
    chunk_map = {r.chunk_id: r.text for r in ctx.chunks}
    for u in idx.units:
        # 每个单元只属于一个 chunk（断点生效，无跨界拼接单元）
        assert u.chunk_id in chunk_map
        assert chunk_map[u.chunk_id][u.char_start : u.char_end] == u.text
        assert "\n" not in u.text  # 单行夹具：跨界拼接（含 \n\n）不可能再出现
        assert u.text in ctx.doc_texts[DOC]
    # 三段各自的句都保留（断点不丢内容）
    joined = "\n".join(u.text for u in idx.units)
    for frag in ("前段 第一 句。", "后段 第二 句。", "缺口后 第一 句。"):
        assert frag in joined


# ④ 表格跨界：表行分布在两个重叠相邻 chunk → 保守切开为各自可独立定位的单元
#    （复用现有多段 evidence 表达；不制造跨 chunk 连续 span）。
def test_table_across_chunks_split() -> None:
    t1 = "标题行\n| 列A | 列B |\n|---|---|\n| 甲 | 1 |"
    t2 = "| 甲 | 1 |\n| 乙 | 2 |\n说明 句。"
    # 构造真实重叠：t1 尾部与 t2 头部共享 "| 甲 | 1 |" 行（token 级）
    overlap = 5  # "| 甲 | 1 |" 的 whitespace token 数（| 甲 | 1 | 共 5 个）
    c1, c2 = _rec("t1", DOC, t1, 0), _rec("t2", DOC, t2, len(t1.split()) - overlap)
    ctx = _ctx(DOC, [c1, c2])
    idx = build_evidence_unit_index(ctx)[DOC]
    chunk_map = {r.chunk_id: r.text for r in ctx.chunks}
    tables = [u for u in idx.units if u.is_table]
    assert tables
    for u in tables:
        assert u.chunk_id in chunk_map
        assert chunk_map[u.chunk_id][u.char_start : u.char_end] == u.text
        assert u.text in ctx.doc_texts[DOC]
    # 表头行随 c1 侧表格单元保留；c2 侧数据行为独立单元（跨界表保守切开）
    assert any("| 列A | 列B |" in u.text for u in tables)
    assert any(u.chunk_id.endswith("#t2") for u in tables)


# ⑤ 预检拒绝（前移到调用前）：声称重叠但文本核对不一致 / 重叠数超窗口 token 数
#    → ValueError，不猜测、不静默拼接。
def test_preflight_rejects_inconsistent_overlap() -> None:
    good = _rec("g", DOC, "甲 内容 一。 乙 内容 二。", 0)
    mismatch = _rec("m", DOC, "完全 不同 的 内容。 新 句。", 2)  # 声称重叠但文本不符
    with pytest.raises(ValueError, match="重叠核对不一致"):
        build_evidence_unit_index(_ctx(DOC, [good, mismatch]))
    overflow = _rec("o", DOC, "太短。", 3)  # 声称重叠 3 token > 窗口 token 数
    with pytest.raises(ValueError, match="超出窗口 token 数"):
        build_evidence_unit_index(_ctx(DOC, [good, overflow]))


# ⑥ 限制性上下文标识：restriction_chunks 命中单元渲染到独立 [RESTRICTIONS] 段，
#    manifest role=theme/restriction；未传入时与旧行为一致。
def test_restriction_context_rendering() -> None:
    theme = _rec("k1", DOC, "主题 事实 句 一。", 0)
    restrict = _rec("k2", DOC, "免责 限制 条款 句。", 10)
    ctx = _ctx(DOC, [theme, restrict])
    idx = build_evidence_unit_index(ctx)
    sm = assign_short_ids(idx)
    block = render_units_block_short(idx, sm, {restrict.chunk_id})
    assert RESTRICTIONS_BLOCK_HEADER.split("（")[0] in block  # [RESTRICTIONS] 段头
    assert block.index("主题 事实 句 一。") < block.index("免责 限制 条款 句。")
    rows = short_id_manifest(idx, sm, {restrict.chunk_id})
    roles = {r["short_id"]: r["role"] for r in rows}
    assert set(roles.values()) == {"theme", "restriction"}
    # 未传入时：旧行为（无 RESTRICTIONS 段），manifest role 全 theme
    assert "[RESTRICTIONS]" not in render_units_block_short(idx, sm)
    assert all(r["role"] == "theme" for r in short_id_manifest(idx, sm))


# ⑦ C1 失败场景级回归（真实批次只读）：非连续子集（C0002 的 c41-c52+c71+c72、
#    C0003 的 c1/c13/c14/c15）在新算法下不存在任何"跨 chunk 拼接形态"单元——
#    全部单元 span ∈ doc_texts（旧版 e00023/e00003 型失败不可能再发生）。
@pytest.mark.skipif(
    not Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738"
    ).exists(),
    reason="C1 实验批次不在本环境",
)
def test_c1_packs_no_cross_chunk_units() -> None:
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    exp = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/gen_run/C1_exp_batch_93738"
    )
    reader = S1BatchReader(batch_dir=exp, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25")
    for ctx in reader.check().selected:
        idx = build_evidence_unit_index(ctx)
        chunk_map = {c.chunk_id: c.text for c in ctx.chunks}
        for doc, index in idx.items():
            doc_text = ctx.doc_texts[doc]
            for u in index.units:
                assert chunk_map[u.chunk_id][u.char_start : u.char_end] == u.text, u.unit_id
                assert u.text in doc_text, f"{u.unit_id} 不在同源 doc_texts（C1 根因回归）"
                # 缺口断点：跨缺口的相邻 chunk 不得有同一单元横跨
                assert u.chunk_id in chunk_map


# ⑧ manifest 累积写与 seed_id 消歧（C1 暴露的覆盖缺陷回归）：多 seed 替身运行后
#    evidence_unit_short_ids.json 含全部 seed 的行（短 ID 按 seed 独立空间，
#    同 short_id 不同 seed 以 seed_id 区分），不再被后续 seed 覆盖。
def test_manifest_accumulates_across_seeds(tmp_path) -> None:
    import json as _json

    from test_s2_insurance_d1_private_e2e_93161 import (
        _make_private_batch,
        _trial_env,
    )

    from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main

    sandbox = tmp_path / "private_corpora"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    # 替身：两行（SEED-000001/SEED-000002 各一条响应），基于各自索引构造单元引用
    from openkb_eval.datasets.builder.s2_generate.evidence_units import (
        build_evidence_unit_index as _build,
    )
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    reader = S1BatchReader(
        batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    stubs = []
    for ctx in reader.check().selected[:2]:
        idx = _build(ctx)
        doc = next(iter(idx))
        u = idx[doc].units[0]
        stubs.append(
            _json.dumps(
                {
                    "status": "generated",
                    "question": f"（替身）{ctx.seed.seed_id} 的约定是什么？",
                    "paraphrases": ["改写一", "改写二"],
                    "difficulty": "medium",
                    "evidence_unit_ids": [u.unit_id],
                    "answer_points": [{"point": u.text[:12], "unit_id": u.unit_id}],
                },
                ensure_ascii=False,
            )
        )
    stub_file = sandbox / "stubs.txt"
    stub_file.write_text("\n".join(stubs) + "\n", encoding="utf-8", newline="\n")
    out = sandbox / "eu_run"
    with _trial_env():
        rc = trial_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub_file),
                "--private-root",
                str(sandbox),
                "--run-id",
                "run-manifest-93742",
                "--evidence-units",
                "--seed-ids",
                "SEED-000001",
                "SEED-000002",
            ]
        )
    assert rc == 0
    rows = _json.loads((out / "evidence_unit_short_ids.json").read_text(encoding="utf-8"))
    seeds = {r.get("seed_id") for r in rows}
    assert seeds == {"SEED-000001", "SEED-000002"}, "manifest 未累积全部 seed（覆盖缺陷回归）"
    # 同 short_id 跨 seed 允许复用，但 (seed_id, stable_unit_id) 可唯一消歧
    keys = [(r["seed_id"], r["stable_unit_id"]) for r in rows]
    assert len(set(keys)) == len(keys)
