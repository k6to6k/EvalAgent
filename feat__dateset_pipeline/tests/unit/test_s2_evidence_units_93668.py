"""证据单元方案回归（需求 93668）：零真实调用；用本轮真实失败响应做离线回归 + 负例拒绝。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = ROOT / "received" / "B20261125_保险小批量包_20261118" / "B-2026-11-25"
D1 = ROOT / "gen_run" / "run-20261118T093902Z-f9261f36"
D2 = ROOT / "gen_run" / "run-20261118T093902Z-f9261f36_retry1"

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    EVIDENCE_UNIT_TEMPLATE_ID,
    EVIDENCE_UNIT_TEMPLATE_VERSION,
    backfill_from_units,
    build_evidence_unit_index,
    render_units_block,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader  # noqa: E402


def _contexts():
    reader = S1BatchReader(
        batch_dir=BATCH, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    return {c.seed.seed_id: c for c in reader.check().selected}


def _real_batch_available() -> bool:
    return (BATCH / "corpus.jsonl").exists()


# ① 索引构建：确定性 ID、逐字一致（chunk 级定位）、表格聚组、同源文本
@pytest.mark.skipif(not _real_batch_available(), reason="受控真实批次不在本环境")
def test_index_build_deterministic_and_verbatim() -> None:
    ctxs = _contexts()
    idx = build_evidence_unit_index(ctxs["SEED-000002"])
    doc = "insurance-e1d902b5d0cd43561ed6cf61"
    index = idx[doc]
    assert index.units, "证据单元为空"
    ids = [u.unit_id for u in index.units]
    assert len(set(ids)) == len(ids), "unit_id 重复"
    assert ids == sorted(ids), "unit_id 非确定性有序"
    # 93742：chunk 级来源定位——单元 text 恒为所属 chunk.text 的连续切片，
    # 且出现在同源 doc_texts（与 generate facts 校验同一文本源）
    chunk_texts = {c.chunk_id: c.text for c in ctxs["SEED-000002"].chunks if c.doc_id == doc}
    for u in index.units:
        assert chunk_texts[u.chunk_id][u.char_start : u.char_end] == u.text
        assert u.text in index.source_text
    assert index.source_text == ctxs["SEED-000002"].doc_texts[doc]
    # 表格单元聚组（本批次 chunk 为单行文本：表格单元=表格行组切片，含 '|'）
    tables = [u for u in index.units if u.is_table]
    assert tables
    assert all("|" in u.text for u in tables)
    # 版本标识（93742 升 0.2.0：来源定位 v2 + 限制性上下文标识）
    assert EVIDENCE_UNIT_TEMPLATE_ID == "qa_d1_evidence_units"
    assert (
        EVIDENCE_UNIT_TEMPLATE_VERSION == "0.2.6"  # 对比要点独立可读
    )  # 96283 任务目标指令区+目标单元标记升版  # 95930 要点输出契约升版


# ② 本轮真实失败响应的离线回归：span→最相近单元；unit 回填后逐字命中
@pytest.mark.skipif(not _real_batch_available() or not D2.exists(), reason="受控运行目录不在本环境")
def test_retry_failure_response_backfill_regression() -> None:
    import difflib

    ctxs = _contexts()
    idx = build_evidence_unit_index(ctxs["SEED-000002"])
    doc = "insurance-e1d902b5d0cd43561ed6cf61"
    index = idx[doc]
    resp = json.loads(
        [
            json.loads(x)
            for x in (D2 / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()
            if x.strip()
        ][0]["raw_response"]
    )
    # 旧协议 span（失败态）：evidence[1] 不命中原文（回归确认根因仍在）
    assert resp["evidence"][1]["span"] not in index.source_text
    # 为其找到语义最相近单元并按新协议回填
    best = max(
        index.units,
        key=lambda u: difflib.SequenceMatcher(None, resp["evidence"][1]["span"], u.text).ratio(),
    )
    payload = {
        "status": "generated",
        "question": resp["question"],
        "paraphrases": resp["paraphrases"],
        "difficulty": resp["difficulty"],
        "evidence_unit_ids": [best.unit_id],
        "answer_points": [
            {"point": best.text[3 : min(len(best.text), 3 + 18)], "unit_id": best.unit_id}
        ],
    }
    filled = backfill_from_units(payload, idx)
    for ev in filled["evidence"]:
        assert ev["span"] in index.source_text, "回填 span 未逐字命中（机制性失败）"
    for ap in filled["answer_points"]:
        assert ap["span"] in index.source_text


# ③ 负例：不存在 ID / 跨文档 / 条件缺失（空 answer_points）
@pytest.mark.skipif(not _real_batch_available(), reason="受控真实批次不在本环境")
def test_negative_rejections() -> None:
    ctxs = _contexts()
    idx = build_evidence_unit_index(ctxs["SEED-000002"])
    u0 = idx["insurance-e1d902b5d0cd43561ed6cf61"].units[0]
    # 不存在的证据 ID
    with pytest.raises(ValueError, match="未知证据单元 ID"):
        backfill_from_units(
            {
                "evidence_unit_ids": ["ev-ffffffff-9999"],
                "answer_points": [{"point": "x", "unit_id": u0.unit_id}],
            },
            idx,
        )
    # 跨产品/跨文档：索引只含本 seed 文档，构造"另一文档单元"注入 lookup 之外不可行，
    # 等价负例 = answer_points 指向不存在 ID
    with pytest.raises(ValueError, match="缺有效 unit_id"):
        backfill_from_units(
            {
                "evidence_unit_ids": [u0.unit_id],
                "answer_points": [{"point": "x", "unit_id": "ev-deadbeef-0000"}],
            },
            idx,
        )
    # 条件缺失：answer_points 为空
    with pytest.raises(ValueError, match="answer_points 为空"):
        backfill_from_units({"evidence_unit_ids": [u0.unit_id], "answer_points": []}, idx)
    # evidence 为空
    with pytest.raises(ValueError, match="evidence_unit_ids 为空"):
        backfill_from_units(
            {"evidence_unit_ids": [], "answer_points": [{"point": "x", "unit_id": u0.unit_id}]}, idx
        )


# ④ 渲染块与新模板版本隔离 + 输入缩减（与旧全文渲染对比）
@pytest.mark.skipif(not _real_batch_available(), reason="受控真实批次不在本环境")
def test_render_block_and_input_reduction() -> None:
    ctxs = _contexts()
    from openkb_eval.datasets.builder.s2_generate.prompts import render_qa_d1_prompt

    render_qa_d1_prompt(ctxs["SEED-000002"])  # 旧渲染可运行（隔离性）
    idx = build_evidence_unit_index(ctxs["SEED-000002"])
    block = render_units_block(idx)
    # 新渲染 = 单元清单（unit_id 行开销如实登记：本批窗口为独立段落、无可省重叠，
    # 输入字符不减反增（ID 行开销 ≈ +14/单元）——缩减结论以实测为准，不虚报）
    doc = "insurance-e1d902b5d0cd43561ed6cf61"
    old_doc_chars = len(ctxs["SEED-000002"].doc_texts[doc])
    id_overhead = sum(len(u.unit_id) + 1 for u in idx[doc].units)
    new_doc_chars = len(idx[doc].source_text) + id_overhead
    assert "ev-" in block and "[EVIDENCE] doc_id=" in block
    print(
        f"旧语料字符={old_doc_chars} 新（去重正文+ID行开销）={new_doc_chars} "
        f"ID行开销={id_overhead}（本批无可省窗口重叠，输入未缩减——如实登记）"
    )
    # 文档模板与证据单元模板独立版本化。
    from openkb_eval.datasets.builder.s2_generate.prompts import (
        PROMPT_TEMPLATE_ID as OLD_ID,
    )
    from openkb_eval.datasets.builder.s2_generate.prompts import (
        PROMPT_TEMPLATE_VERSION as OLD_VER,
    )

    assert (OLD_ID, OLD_VER) == ("qa_d1_question_gen", "0.8.0")
