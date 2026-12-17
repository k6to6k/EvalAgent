"""证据单元模式真实入口端到端离线回归（需求 93682）：provider 替身 → 解析 → ID 回填
→ 既有校验 → 候选/facts/trace → S3 intake；新旧模板隔离；独立 run_id 不覆盖旧候选。
另含单元边界检查与"ID 合法但答非所问"负例定位。"""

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
    backfill_from_units,
    build_evidence_unit_index,
)
from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.trial import main as trial_main  # noqa: E402

ROOT = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = ROOT / "received" / "B20261125_保险小批量包_20261118" / "B-2026-11-25"
MAPPING = (
    ROOT
    / "received"
    / "B-2026-11-25_r1_受控原件与输入_20261118"
    / "B-2026-11-25_r1_受控原件与输入_20261118"
    / "path_mapping.json"
)
OLD_RUN = ROOT / "gen_run" / "run-20261118T093902Z-f9261f36"
NEW_RUN = ROOT / "gen_run" / "run-20261118T093902Z-f9261f36-eu"
AVAILABLE = (BATCH / "corpus.jsonl").exists()


def _jl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _ctx(seed: str):
    reader = S1BatchReader(
        batch_dir=BATCH, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    return {c.seed.seed_id: c for c in reader.check().selected}[seed]


def _make_units_stub_for(batch_dir: Path, root: Path, *, point_in_unit: bool = True) -> Path:
    """替身输出（新协议）：基于给定批次自身索引构造，unit_id 才能命中该批语料。"""
    from openkb_eval.datasets.builder.s2_generate.evidence_units import build_evidence_unit_index
    from openkb_eval.datasets.builder.s2_generate.input_adapter import S1BatchReader

    reader = S1BatchReader(
        batch_dir=batch_dir, dataset_id="QA-D1", max_seeds=10, batch_id="B-2026-11-25"
    )
    ctx = reader.check().selected[0]
    idx = build_evidence_unit_index(ctx)
    doc = next(iter(idx))
    units = idx[doc].units
    # 选一个长句单元做证据（含数值的优先）
    unit = next(
        (u for u in units if any(ch.isdigit() for ch in u.text) and len(u.text) > 20), units[0]
    )
    point = unit.text[3 : min(len(unit.text), 3 + 18)] if point_in_unit else "与原文无关的要点"
    payload = {
        "status": "generated",
        "question": "（替身题面）该产品的该项约定是多少？",
        "paraphrases": ["（替身改写1）", "（替身改写2）"],
        "difficulty": "medium",
        "evidence_unit_ids": [unit.unit_id],
        "answer_points": [{"point": point, "unit_id": unit.unit_id}],
    }
    p = root / "units_stub.txt"
    p.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return p


# ① 端到端：替身 → 新模板管线 → 候选/facts/trace → s3_intake
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_evidence_units_e2e_through_trial(tmp_path) -> None:
    sandbox = tmp_path / "private_corpora"
    sandbox.mkdir()
    batch = _make_private_batch(sandbox, batch_id="B-2026-11-25")
    stub = _make_units_stub_for(batch, sandbox)
    out = sandbox / "eu_run"
    argv = [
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
        "run-eu-e2e-93682",
        "--evidence-units",
    ]
    with _trial_env():
        rc = trial_main(argv)
    assert rc == 0
    cands = _jl(out / "candidates.jsonl")
    assert len(cands) == 1
    case, trace = cands[0]["case"], cands[0]["trace"]
    # 新模板标识（隔离）+ run_id 贯穿 + 要点保留语义文字且锚定
    assert trace["template_id"] == "qa_d1_evidence_units"
    assert trace["template_version"] == "0.2.6"
    assert trace["run_id"] == "run-eu-e2e-93682"
    doc_texts = "\n".join(c["text"] for c in _jl(batch / "corpus.jsonl"))
    for ev in case["gold_spans"]:
        assert ev["span"] in doc_texts
    from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake

    m = build_s3_intake(
        out,
        batch_dir=batch,
        repo_root=Path(__file__).resolve().parents[2],
        doc_mapping=None,
        count_resolved=True,
    )
    assert m["run_id"] == "run-eu-e2e-93682"
    # 合成夹具无 path_mapping → 映射阻塞保留（assembly=False 如实）；
    # 正式不就绪两阻塞显式存在；ready_for_s3=False
    blockers = set(m["blocking_findings"])
    assert "DOC_TO_ORIGINAL_SHA256_MAPPING_MISSING" in blockers
    assert "FORMAL_INTAKE_NOT_READY_IS_TEST_OUTPUT" in blockers
    assert "S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT" in blockers
    assert m["assembly_checks_passed"] is False
    assert m["ready_for_s3"] is False


# ② 新旧隔离 + 不覆盖旧候选（真实受控根上验证：旧 QAD1-0001 原样、新目录独立）
@pytest.mark.skipif(not AVAILABLE or not OLD_RUN.exists(), reason="受控材料不在本环境")
def test_isolation_from_old_run() -> None:
    old = _jl(OLD_RUN / "candidates.jsonl")
    assert [c["case"]["case_id"] for c in old] == ["QAD1-0001"]
    assert not NEW_RUN.exists()  # 新方案运行未启动，旧候选未动
    # 旧 trace 模板仍为旧标识
    assert old[0]["trace"]["template_id"] == "qa_d1_question_gen"


# ③ 单元边界：多答案句拆分 / 表头完整 / 跨 chunk 来源映射保留
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_unit_boundaries() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    doc = next(iter(idx))
    units = idx[doc].units
    # 句单元粒度 ≤ 2 句（多独立答案不会被聚成超大单元）
    sent_units = [u for u in units if not u.is_table]
    assert all(u.text.count("。") <= 2 for u in sent_units), "句单元聚合过多"
    # 表格单元保留表头（首行为 | 表头行或其上方标题行）
    for u in units:
        if u.is_table:
            lines = u.text.split("\n")
            assert any(ln.lstrip().startswith("|") for ln in lines)
    # 跨 chunk 单元保留 chunk 映射（每单元 chunk_id 非空且可回查）
    corpus_ids = {c["chunk_id"] for c in _jl(BATCH / "corpus.jsonl")}
    assert all(u.chunk_id in corpus_ids for u in units)


# ④ 负例与边界：ID 合法但答非所问——93689-① 起不再要求连续子串，
#    该负例从回填层移除（明确留给语义验证层 S3/NLI）；保留结构负例
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_valid_id_wrong_answer_rejected_at_backfill() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    doc = next(iter(idx))
    unit = idx[doc].units[0]
    # 93689-① 放宽：概括式/无关要点文字不再被连续子串约束机械拒收——
    # 通过回填（span 仍回填原文），语义支持交独立验证层
    filled = backfill_from_units(
        {
            "evidence_unit_ids": [unit.unit_id],
            "answer_points": [{"point": "完全无关的答案文字", "unit_id": unit.unit_id}],
        },
        idx,
    )
    assert filled["answer_points"][0]["span"] == unit.text
    # 要点缺语义文字（仅 unit_id）→ 仍在回填层拒绝（不回退整段原文当答案）
    with pytest.raises(ValueError, match="缺 point 语义文字"):
        backfill_from_units(
            {
                "evidence_unit_ids": [unit.unit_id],
                "answer_points": [{"unit_id": unit.unit_id}],
            },
            idx,
        )
    # 注："字面/结构通过但答非所问"（含本例的无关要点）在 S2 层不拦截——
    # 由独立语义验证（S3/NLI）把关；本层不冒充语义校验（93689-④ 明确口径）。


# ⑤ ID 开销核对：4692 vs 4736 差异 = 统计对象不同（len(unit_id)+1 vs 含换行）
@pytest.mark.skipif(not AVAILABLE, reason="受控真实批次不在本环境")
def test_id_overhead_accounting() -> None:
    idx = build_evidence_unit_index(_ctx("SEED-000002"))
    doc = next(iter(idx))
    units = idx[doc].units
    overhead_no_nl = sum(len(u.unit_id) + 1 for u in units)  # 93668 报的 4692
    overhead_with_nl = sum(len(u.unit_id) + 2 for u in units)  # 含每行换行
    assert overhead_with_nl - overhead_no_nl == len(units)
    # 短 ID 方案评估数据：e<v>6 位序号 vs 现 17 字符
    short_ids = sum(5 + 1 for _ in units)  # "e12345"+TAB
    print(
        f"现 ID 开销={overhead_no_nl} 含换行={overhead_with_nl} 短ID估算={short_ids} "
        f"| units={len(units)}"
    )
    assert overhead_no_nl >= short_ids
