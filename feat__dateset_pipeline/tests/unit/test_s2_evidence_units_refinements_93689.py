"""93689 收尾回归：要点放宽/短 ID/负例/边界核实/端到端含映射表落盘。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_s2_insurance_d1_private_e2e_93161 import (  # noqa: E402
    _make_private_batch,
    _trial_env,
)

from openkb_eval.datasets.builder.s2_generate.evidence_units import (  # noqa: E402
    assign_short_ids,
    backfill_from_units,
    build_evidence_unit_index,
    render_units_block_short,
    short_id_manifest,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main  # noqa: E402

ROOT = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = ROOT / "received" / "B20261125_保险小批量包_20261118" / "B-2026-11-25"
AVAILABLE = (BATCH / "corpus.jsonl").exists()


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _ctx(seed: str):
    reader = S1BatchReader(
        batch_dir=BATCH, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    return {c.seed.seed_id: c for c in reader.check().selected}[seed]


# ① 正确概括（非连续子串）不再被机械拒收
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_paraphrase_point_not_rejected() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    doc = next(iter(idx))
    unit = idx[doc].units[10]
    # 概括式要点：不在原文中逐字出现（如换算/归纳表述）
    paraphrase = "该产品等待期为九十天（即 3 个月），适用于全部被保险人"
    filled = backfill_from_units(
        {
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [{"point": paraphrase, "unit_id": unit.unit_id}],
        },
        idx,
    )
    assert filled["answer_points"][0]["point"] == paraphrase
    assert filled["answer_points"][0]["span"] == unit.text  # span 仍回填原文
    # 空要点仍拒（保留语义检查，不默认通过）
    with pytest.raises(ValueError, match="缺 point 语义文字"):
        backfill_from_units(
            {
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"unit_id": unit.unit_id}],
            },
            idx,
        )


# ② 短 ID：唯一性/确定性/映射表完整/渲染格式
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_short_ids() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    sm1 = assign_short_ids(idx)
    sm2 = assign_short_ids(idx)
    assert sm1 == sm2  # 运行内确定性（同输入同映射）
    shorts = list(sm1.values())
    assert len(set(shorts)) == len(shorts)  # 全输入唯一
    assert all(s.startswith("e") and len(s) == 6 for s in shorts)
    rows = short_id_manifest(idx, sm1)
    assert len(rows) == sum(len(i.units) for i in idx.values())
    assert all(
        {
            "short_id",
            "stable_unit_id",
            "doc_id",
            "chunk_id",
            "char_range",
            "token_range",
            "is_table",
        }
        <= set(r)
        for r in rows
    )
    block = render_units_block_short(idx, sm1)
    assert "\te" in block or block.split("\n")[1].startswith("e")
    assert "[EVIDENCE] doc_id=" in block  # doc 头保留完整 doc_id


# ③ 负例继续拒收：不存在 ID / 跨文档
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_negatives_still_rejected() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    doc = next(iter(idx))
    unit = idx[doc].units[0]
    with pytest.raises(ValueError, match="未知证据单元 ID"):
        backfill_from_units(
            {
                "evidence_unit_ids": ["ev-ffffffff-9999"],
                "answer_points": [{"point": "x", "unit_id": unit.unit_id}],
            },
            idx,
        )
    with pytest.raises(ValueError, match="缺有效 unit_id"):
        backfill_from_units(
            {
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"point": "x", "unit_id": "e99999"}],
            },
            idx,
        )


# ④ 边界核实：条件/例外不拆散（含"除外/例外/但"句的单元完整性）+ 表格跨 chunk 映射
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_conditions_exceptions_and_table_mapping() -> None:
    ctx = _ctx("SEED-000002")
    idx = build_evidence_unit_index(ctx)
    doc = next(iter(idx))
    units = idx[doc].units
    # 条件/例外句：含关键词的单元必须完整（句边界不切断条件从句）
    cond_units = [
        u
        for u in units
        if not u.is_table and any(k in u.text for k in ("除外", "例外", "但", "若", "如果"))
    ]
    assert cond_units, "条件/例外句单元不存在（切分异常）"
    for u in cond_units:
        # 句单元完整性：以句读结尾（不被硬截断）
        assert u.text.rstrip().endswith(("。", "；", "？", "！", ":")), u.unit_id
    # 表格单元：含表头行（| 分隔）且 chunk 映射保留（可跨多行）
    tables = [u for u in units if u.is_table]
    assert tables
    corpus_chunks = {c["chunk_id"] for c in _jl(BATCH / "corpus.jsonl")}
    for u in tables:
        assert u.chunk_id in corpus_chunks, "表格单元 chunk 映射丢失"
        lines = u.text.split("\n")
        assert sum(1 for ln in lines if ln.lstrip().startswith("|")) >= 1
    # 跨 chunk 映射核对：去重文本与 chunk 归属一致（segments 或退化首 chunk）
    doc_chunk_ids = {c["chunk_id"] for c in _jl(BATCH / "corpus.jsonl") if c["doc_id"] == doc}
    assert all(u.chunk_id in doc_chunk_ids for u in units)


# ⑤ 端到端：替身（短 ID 形态）→ 候选 + 映射表落盘
def test_e2e_short_id_run(tmp_path) -> None:
    sandbox = tmp_path / "private_corpora"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    # 构造短 ID 替身：从夹具自身索引取单元，用短 ID 输出
    reader = S1BatchReader(
        batch_dir=batch, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    ctx0 = reader.check().selected[0]
    idx = build_evidence_unit_index(ctx0)
    sm = assign_short_ids(idx)
    doc = next(iter(idx))
    unit = idx[doc].units[0]
    stub = sandbox / "stub_short.txt"
    stub.write_text(
        json.dumps(
            {
                "status": "generated",
                "question": "（短ID替身题面）该约定是多少？",
                "paraphrases": ["改写一", "改写二"],
                "difficulty": "medium",
                "evidence_unit_ids": [sm[unit.unit_id]],  # 注意：替身输出短 ID
                "answer_points": [{"point": "概括式要点（非逐字）", "unit_id": sm[unit.unit_id]}],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    out = sandbox / "eu_short_run"
    with _trial_env():
        rc = trial_main(
            [
                "--batch-dir",
                str(batch),
                "--output-dir",
                str(out),
                "--confirm-synthetic-test",
                "--stub-responses",
                str(stub),
                "--private-root",
                str(sandbox),
                "--run-id",
                "run-short-93689",
                "--evidence-units",
            ]
        )
    assert rc == 0
    # 映射表落盘
    mp = out / "evidence_unit_short_ids.json"
    assert mp.exists()
    rows = json.loads(mp.read_text(encoding="utf-8"))  # JSON 数组（非 JSONL）
    assert rows and all("stable_unit_id" in r and "doc_id" in r for r in rows)
    # 93742：短 ID 按 seed 独立空间（多 seed 运行不再覆盖/碰撞）——
    # seed 内唯一 + (seed_id, short_id) 全表唯一消歧
    by_seed: dict[str, set[str]] = {}
    for r in rows:
        by_seed.setdefault(r["seed_id"], set()).add(r["short_id"])
    assert all(len(s) == sum(1 for r in rows if r["seed_id"] == k) for k, s in by_seed.items())
    assert len({(r["seed_id"], r["short_id"]) for r in rows}) == len(rows)
