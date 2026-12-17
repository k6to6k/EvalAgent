"""102886 D7 收紧回归：蔡俊杰独立复核 9 类变更 → validate_d7_case 逐类拦截。

九类：①题面 ②变体 ③证据片段 ④等级 ⑤固定来源版本/revision ⑥K
⑦counts/mix ⑧source 继承 ⑨hop_count。另含 runner 幂等（同目录重跑/
失败重跑不覆盖旧题不重复占号）与内容摘要 helper 独立复算。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    CONTENT_DIGEST_ALGO,
    CONTENT_DIGEST_FIELDS,
    D7DerivationError,
    D7SourceCase,
    compute_d7_content_digest,
    derive_d7_case,
    run_qad7_offline,
    validate_d7_case,
)

VERSIONS = {"QA-D1": "82题集@98689链", "QA-D2": "99836包 r1", "QA-D3": "99830增量包"}


def _d1_source() -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question="某保险产品涵盖哪三种先进疗法？",
        gold_doc_ids=["insurance-98408a17e7eb1dd597a9f988"],
        answer_points=["质子重离子", "硼中子俘获", "光免疫疗法"],
        gold_spans=["覆盖以下三种先进疗法："],
        paraphrases=["三种先进疗法分别是什么？"],
        source_enum="synthetic",
        source_fact="revision_final_95945（模型生成原题+人工修订 r2/r3）",
        relevance_grades_source={"insurance-98408a17e7eb1dd597a9f988": 3},
        source_path="98689/QA-D1_全部题目_最新完整版.jsonl",
        content_sha256="e15800ba" + "0" * 56,
    )


def _d3_source(hop_count: int | None = 2) -> D7SourceCase:
    return D7SourceCase(
        case_id="QAD3-0015", dataset_id="QA-D3", revision="r2",
        question="某用户注册账号名称含违禁言论是否被禁止？",
        gold_doc_ids=["insurance-45245616cb71b46ffc517a70", "insurance-4ff11d4a5992064065c5b5bf"],
        answer_points=["hop1", "hop2"],
        gold_spans=[{"doc_id": "insurance-45245616cb71b46ffc517a70", "span": "第八条"},
                    {"doc_id": "insurance-4ff11d4a5992064065c5b5bf", "span": "第六条"}],
        paraphrases=["变体一", "变体二"],
        hop_count=hop_count,
        # 105097-蔡①：QAD3-0015 原始生成 case.source=synthetic（99813 T2）
        # ——不以修订方式定 source；人工修订方式另记 source_revision_record
        source_enum="synthetic",
        source_fact="原始生成候选 case.source=synthetic（99813 T2）——不以修订方式定 source",
        source_revision_record="99830 D3三题_补正 r2=离线人工修订（零模型调用）",
        relevance_grades_source=None,
        source_path="99830/D3三题_补正/QAD3-0015_r2/candidate.json",
    )


def _base_record() -> tuple[dict, D7SourceCase]:
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    return rec, src


# ===== ① 题面 =====
def test_1_question_drift_rejected():
    rec, src = _base_record()
    rec["question"] = rec["question"] + "？"
    assert any("① 题面" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ② 变体 =====
def test_2_paraphrase_drift_without_registration_rejected():
    rec, src = _base_record()
    rec["paraphrases"] = ["未登记的变体"]
    assert any("② paraphrases" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_2_manual_supplement_registered_passes():
    src = _d1_source().model_copy(update={"paraphrases": None})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS,
                         manual_paraphrases=["人工补齐变体一", "人工补齐变体二"])
    assert rec["metadata"]["paraphrases_provenance"].startswith("manual_supplement_102886")
    assert not any("②" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_2_source_null_variant_without_registration_rejected():
    src = _d1_source().model_copy(update={"paraphrases": None})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec["paraphrases"] = ["偷偷补的变体"]
    assert any("② 源题 paraphrases=null" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ③ 证据片段 =====
def test_3_span_drift_rejected():
    rec, src = _base_record()
    rec["gold_spans"][0]["span"] = "被改写的片段"
    assert any("③ gold_spans" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_3_string_and_structured_forms_equivalent():
    src = _d1_source()
    structured = derive_d7_case(src, source_dataset_versions=VERSIONS)
    src2 = src.model_copy(update={
        "gold_spans": [{"doc_id": "insurance-98408a17e7eb1dd597a9f988",
                        "span": "覆盖以下三种先进疗法："}]})
    structured2 = derive_d7_case(src2, source_dataset_versions=VERSIONS)
    assert structured["gold_spans"] == structured2["gold_spans"]


# ===== ④ 等级 =====
def test_4_uniform_grade3_without_basis_rejected():
    rec, src = _base_record()
    rec["relevance_grades"] = [{"doc_id": d, "grade": 3} for d in src.gold_doc_ids]
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("④" in i and "basis" in i for i in issues)


def test_4_placeholder_marked_when_source_missing():
    src = _d1_source().model_copy(update={"relevance_grades_source": None})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    assert all(g["basis"] == "diagnostic_placeholder_pending_source_value"
               for g in rec["relevance_grades"])
    assert rec["metadata"]["relevance_grades_missing_source_value"] == src.gold_doc_ids
    assert not any("④" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_4_inherited_must_equal_source_value():
    src = _d1_source().model_copy(update={"relevance_grades_source": {"insurance-98408a17e7eb1dd597a9f988": 4}})
    rec = derive_d7_case(src, source_dataset_versions=VERSIONS)
    assert rec["relevance_grades"][0]["grade"] == 4
    assert rec["relevance_grades"][0]["basis"] == "inherited_from_source"
    rec2 = dict(rec)
    rec2["relevance_grades"] = [{"doc_id": src.gold_doc_ids[0], "grade": 3,
                                 "basis": "inherited_from_source"}]
    assert any("④ doc" in i for i in validate_d7_case(rec2, {"QAD1-0001": src}))


# ===== ⑤ 固定来源版本/revision =====
def test_5_revision_drift_rejected():
    rec, src = _base_record()
    rec["metadata"]["source_revision"] = "r1"
    assert any("⑤" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_5_missing_version_entry_rejected():
    rec, src = _base_record()
    rec["source_dataset_versions"] = {"QA-D2": "99836包 r1"}
    assert any("⑤" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ⑥ K =====
def test_6_k_missing_rejected():
    rec, src = _base_record()
    rec["evaluation_k"] = None
    assert any("⑥" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


def test_6_explicit_k_conflict_raises_and_flagged():
    src = _d1_source().model_copy(update={"evaluation_k": 20})
    with pytest.raises(D7DerivationError):
        derive_d7_case(src, source_dataset_versions=VERSIONS)
    rec, src2 = _base_record()
    rec["evaluation_k"] = 20
    assert any("⑥" in i for i in validate_d7_case(rec, {"QAD1-0001": src2}))


# ===== ⑦ counts/mix =====
def test_7_mix_key_must_match_primary():
    rec, src = _base_record()
    rec["source_dataset_mix"] = {"QA-D2": 1.0}
    assert any("⑦" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))
    rec["source_dataset_counts"] = {"QA-D1": 2}
    assert any("⑦" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ⑧ source 继承 =====
def test_8_source_mismatch_rejected():
    rec, src = _base_record()
    rec["metadata"]["source"] = "production"
    assert any("⑧ metadata.source" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))
    rec2, src2 = _base_record()
    rec2["metadata"].pop("source_fact")
    assert any("⑧ 源题来源事实" in i for i in validate_d7_case(rec2, {"QAD1-0001": src2}))


def test_8_enum_status_required():
    rec, src = _base_record()
    rec["metadata"].pop("source_enum_status")
    assert any("⑧ source 枚举语义状态" in i for i in validate_d7_case(rec, {"QAD1-0001": src}))


# ===== ⑨ hop_count =====
def test_9_d3_missing_hop_count_rejected():
    with pytest.raises((D7DerivationError, ValidationError)):
        _d3_source(hop_count=None)


def test_9_d3_invalid_hop_count_rejected_not_default_20():
    with pytest.raises((D7DerivationError, ValidationError)):
        _d3_source(hop_count=5)
    with pytest.raises((D7DerivationError, ValidationError)):
        _d3_source(hop_count=1)


def test_9_d3_k_by_hop_count():
    rec = derive_d7_case(_d3_source(hop_count=2), source_dataset_versions=VERSIONS)
    assert rec["evaluation_k"] == 10 and rec["hop_count"] == 2
    rec4 = derive_d7_case(_d3_source(hop_count=3), source_dataset_versions=VERSIONS)
    assert rec4["evaluation_k"] == 20
    assert not validate_d7_case(rec, {"QAD3-0015": _d3_source(hop_count=2)})


def test_9_non_d3_with_hop_count_rejected():
    raw = _d1_source().model_dump()
    raw["hop_count"] = 2
    with pytest.raises((D7DerivationError, ValidationError)):
        _ = D7SourceCase(**raw)


# ===== 内容摘要 helper =====
def test_digest_recomputable_and_metadata_orthogonal():
    rec, src = _base_record()
    rec["case_id"] = "QAD7-0001"
    rec["content_digest"] = compute_d7_content_digest(rec)
    # 由交付终态独立复算（同输入字段）
    obj = {k: rec.get(k) for k in CONTENT_DIGEST_FIELDS}
    import hashlib as _h
    expect = _h.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8")).hexdigest()
    assert rec["content_digest"] == expect
    # 纯 metadata 登记字段补齐不影响摘要（契约说明）
    rec2 = json.loads(json.dumps(rec, ensure_ascii=False))
    rec2["metadata"]["formal_version_status"] = "已登记（示例）"
    assert compute_d7_content_digest(rec2) == rec["content_digest"]
    # 内容字段变化 → 摘要变化
    rec3 = json.loads(json.dumps(rec, ensure_ascii=False))
    rec3["answer_points"] = ["改动后的要点"]
    assert compute_d7_content_digest(rec3) != rec["content_digest"]
    assert CONTENT_DIGEST_ALGO == "s2-qad7-content-digest/1"


# ===== runner 幂等：同目录重跑 / 失败重跑不覆盖旧题不重复占号 =====
def _write_broken_case(tmp_path: Path, case_id: str) -> None:
    d = tmp_path / case_id
    d.mkdir(exist_ok=True)
    (d / "d7_candidate.json").write_text("{ broken", encoding="utf-8")


def test_runner_idempotent_rerun(tmp_path: Path):
    src = _d1_source()
    s1 = run_qad7_offline([src], tmp_path, source_dataset_versions=VERSIONS)
    assert s1["derived"] == 1 and not s1["per_case"][0]["issues"]
    first = (tmp_path / "QAD7-0001" / "d7_candidate.json").read_text(encoding="utf-8")
    # 同稳定输入身份重放（105097-蔡④）：复用原 case——不覆盖、不重复占号
    s2 = run_qad7_offline([src], tmp_path, source_dataset_versions=VERSIONS)
    assert s2["skipped_existing"] == 1 and s2["identity_reused"] == 1
    assert not s2["per_case"][0]["replay_drift_issues"]
    assert (tmp_path / "QAD7-0001" / "d7_candidate.json").read_text(encoding="utf-8") == first
    assert not (tmp_path / "QAD7-0002").exists()
    # 损坏产物 + 重跑（105097-蔡④）：明确报错——不静默跳过、不覆盖、不重复占号
    _write_broken_case(tmp_path, "QAD7-0001")
    with pytest.raises(D7DerivationError, match="损坏"):
        run_qad7_offline([src], tmp_path, source_dataset_versions=VERSIONS)
    assert (tmp_path / "QAD7-0001" / "d7_candidate.json").read_text(encoding="utf-8") == "{ broken"
    assert not (tmp_path / "QAD7-0002").exists()


def test_runner_d3_without_hop_count_rejected(tmp_path: Path):
    raw = _d3_source(hop_count=2).model_dump()
    raw["hop_count"] = None
    with pytest.raises((D7DerivationError, ValidationError)):
        _ = D7SourceCase(**raw)
    summary = run_qad7_offline([], tmp_path, source_dataset_versions=VERSIONS)
    assert summary["sources_total"] == 0
