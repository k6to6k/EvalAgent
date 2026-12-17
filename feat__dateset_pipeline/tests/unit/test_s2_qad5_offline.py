"""QA-D5 离线最小原型回归（需求 91899）：零真实模型调用。

覆盖：D5 与检索类字段区别（负断言：无 gold_doc_ids/relevance_grades/evaluation_k）；
样例契约与自动检查（含破坏检测）；三草案预期标签一律 pending_review（不自动
金标准）；人工编写+测试用途标注；编号不重分配；指纹自检；规范未明确项在册。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad5 import (
    COVERAGE_TAGS,
    OPEN_QUESTIONS,
    D5SampleMaterial,
    build_qad5_allocator,
    load_samples,
    run_qad5_offline,
    validate_d5_sample,
)

REPO = Path(__file__).resolve().parents[2]
SAMPLES = REPO / "data/s2_integration/qad5_offline_samples_20261115/samples.jsonl"
RUN = REPO / "data/s2_integration/qad5_offline_run_20261115"
B_CORPUS = REPO / "data/s2_integration/B-2026-11-02/input_snapshot/corpus.jsonl"


def _mats() -> list[D5SampleMaterial]:
    return load_samples(SAMPLES)


# ① 样例契约：3 条覆盖三类形态；原文快照与 B-2026-11-02 语料逐字一致（不改历史）
def test_samples_contract() -> None:
    if not SAMPLES.exists():
        pytest.skip("D5 样例尚未生成")
    mats = _mats()
    assert len(mats) == 3 and {m.coverage for m in mats} == set(COVERAGE_TAGS)
    orig = {}
    for line in B_CORPUS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            c = json.loads(line)
            orig[c["doc_id"]] = c["text"]
    for m in mats:
        assert m.source_doc_text == orig[m.source_doc_id]  # 快照逐字一致
        assert (
            m.source_doc_text_sha256
            == hashlib.sha256(m.source_doc_text.encode("utf-8")).hexdigest()
        )
        assert m.authored_by == "human" and m.is_test_output is True
        assert 2 <= len(m.paraphrases) <= 3
        assert m.scope_notes  # 91901：边界/范围登记在位
        assert validate_d5_sample(m) == []
    # 91901 修正：报销题金额居区间内部（规避两千元端点开闭歧义）
    s1 = next(m for m in mats if m.sample_id == "QAD5-S1")
    assert "一千五百元" in s1.question and "两千元" not in s1.question
    # 培训题保留『不少于』下限与线上考核条件
    s3 = next(m for m in mats if m.sample_id == "QAD5-S3")
    assert any("不少于四十学时" in kf["fact"] for kf in s3.key_facts)
    assert any("不少于二十四学时" in kf["fact"] for kf in s3.key_facts)
    assert any("考核" in kf["fact"] for kf in s3.key_facts)
    # 年假题：司龄基准边界已登记
    s2 = next(m for m in mats if m.sample_id == "QAD5-S2")
    assert any("司龄" in n and "基准" in n for n in s2.scope_notes)


# ② 与检索类的字段区别：D5 候选无检索类字段（不得 D1 改号冒充）
def test_d5_schema_distinct_from_retrieval() -> None:
    if not (RUN / "candidates.jsonl").exists():
        pytest.skip("D5 离线运行产物尚未生成")
    recs = [
        json.loads(x)
        for x in (RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(recs) == 3
    for r in recs:
        c = r["case"]
        assert c["dataset_id"] == "QA-D5" and c["case_id"].startswith("QAD5-")
        blob = json.dumps(c, ensure_ascii=False)
        for banned in ("gold_doc_ids", "relevance_grades", "evaluation_k", "gold_spans"):
            assert banned not in blob, banned  # 检索类字段不得出现
        # D5 核心字段在位：gold_answer / key_facts / required_citations
        assert c["gold_answer"] and c["key_facts"] and c["required_citations"]
        assert all({"doc_id", "fact"} <= set(rc) for rc in c["required_citations"])
        # 可独立核验：key_fact 证据 span 逐字∈原文（存 metadata 不冒充契约字段）
        text = next(m for m in _mats() if m.sample_id == r["trace"]["sample_id"]).source_doc_text
        for ev in c["metadata"]["key_fact_evidence"]:
            assert ev["evidence_span"] in text
            assert ev["doc_id"] == c["required_citations"][0]["doc_id"]
        assert r["trace"]["model_calls"] == 0  # 零模型调用


# ③ 三草案：恰好三种 variant；预期标签一律 pending_review（不自动视为金标准）；
#    每条改动草案登记"改动事实+依据"（91901）；negative 例仅为待审登记
def test_three_answer_drafts_pending_review() -> None:
    recs = [
        json.loads(x)
        for x in (RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    for r in recs:
        drafts = r["case"]["metadata"]["answer_drafts"]
        assert {d["variant"] for d in drafts} == {
            "complete",
            "missing_key_fact",
            "unsupported_fact",
        }
        assert all(d["expected_label"] == "pending_review" for d in drafts)
        miss = next(d for d in drafts if d["variant"] == "missing_key_fact")
        assert isinstance(miss["missing_fact_index"], int)
        assert "改动事实" in miss["note"] and "依据" in miss["note"]  # 91901
        unsup = next(d for d in drafts if d["variant"] == "unsupported_fact")
        assert (
            unsup["ungrounded_fact"]
            and unsup["ungrounded_fact"]
            not in next(
                m for m in _mats() if m.sample_id == r["trace"]["sample_id"]
            ).source_doc_text
        )
        assert "改动事实" in unsup["note"] and "依据" in unsup["note"]
        assert "待审负例" in unsup["note"]  # 不宣称语义无依据
        assert "scope_notes" in r["case"]["metadata"]  # 边界登记入候选
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    assert s["answer_draft_expected_labels"].startswith("pending_review")
    assert "不构成语义无依据的证明" in s["answer_draft_expected_labels"]


# ④ 破坏检测：证据 span 不在原文 / 无依据句其实有依据 → 拒绝
def test_tampering_detected(tmp_path: Path) -> None:
    m = _mats()[0]
    bad_span = json.loads(json.dumps(m.model_dump()))
    bad_span["key_facts"][0]["evidence_span"] = "单笔低于一百元免于审批（不在原文）"
    issues = validate_d5_sample(D5SampleMaterial.model_validate(bad_span))
    assert any("evidence_span 不在原文" in i for i in issues)
    bad_unsup = json.loads(json.dumps(m.model_dump()))
    for d in bad_unsup["answer_drafts"]:
        if d["variant"] == "unsupported_fact":
            d["ungrounded_fact"] = (
                "所有报销均须提供原始发票，发票抬头须与公司全称一致。"  # 原文存在
            )
            d["text"] = (
                d["text"].split("另外")[0] + "所有报销均须提供原始发票，发票抬头须与公司全称一致。"
            )
    issues2 = validate_d5_sample(D5SampleMaterial.model_validate(bad_unsup))
    assert any("无依据句实际存在" in i for i in issues2)
    # 覆盖形态不齐 → 入口拒绝
    with pytest.raises(ValueError, match="覆盖"):
        run_qad5_offline(materials=[m], out_dir=tmp_path / "x1", data_root=tmp_path, batch_id="B")


# ⑤ 入口：编号不重分配（复跑从 0004 起）+ 输出目录非空拒绝 + 指纹自检
def test_entry_point_guards_and_digest(tmp_path: Path) -> None:
    mats = _mats()
    s1 = run_qad5_offline(
        materials=mats, out_dir=tmp_path / "r1", data_root=tmp_path, batch_id="B-D5-T1"
    )
    assert [o["case_id"] for o in s1["outcomes"]] == ["QAD5-0001", "QAD5-0002", "QAD5-0003"]
    s2 = run_qad5_offline(
        materials=mats, out_dir=tmp_path / "r2", data_root=tmp_path, batch_id="B-D5-T2"
    )
    assert [o["case_id"] for o in s2["outcomes"]] == ["QAD5-0004", "QAD5-0005", "QAD5-0006"]
    with pytest.raises(ValueError, match="非空"):
        run_qad5_offline(
            materials=mats, out_dir=tmp_path / "r1", data_root=tmp_path, batch_id="B-D5-T3"
        )
    # 真实数据回归 + 已有运行登记
    real = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    actual = hashlib.sha256((RUN / "candidates.jsonl").read_bytes()).hexdigest()
    assert real["delivery_digests"]["candidates.jsonl"] == actual
    assert build_qad5_allocator(REPO / "data/s2_integration").next_id() == "QAD5-0004"


# ⑥ 规范未明确项在册（只列不擅定；91901 口径修订断言）
def test_open_questions_recorded() -> None:
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    assert len(s["open_questions"]) == len(OPEN_QUESTIONS) >= 6
    blob = " ".join(s["open_questions"])
    for kw in (
        "原型实现选择",
        "拆分粒度",
        "pending_review",
        "上下文快照",
        "人工待核实",
        "判分阈值",
    ):
        assert kw in blob, kw
    assert "双标" not in blob or "撤回" in blob  # 撤回"必须双标+κ门"预设
    assert "原型实现选择" in s["citations_mapping_note"]
    assert "不实现" in s["scoring_note"]
    assert "李悦" in s["semantic_disclaimer"]  # 按李悦流程：双人观测独立记账
    assert s["model_calls"] == 0 and s["http_requests_used"] == 0
