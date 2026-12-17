"""100048：QA-D6 消费/校验 + QA-D7 派生血缘——离线回归（零模型调用）。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from openkb_eval.datasets.builder.s2_generate.qad6 import (  # noqa: E402
    ENTITY_TYPES,
    RELATION_TYPES,
    D6GoldEntity,
    validate_d6_sample,
)
from openkb_eval.datasets.builder.s2_generate.qad7 import (  # noqa: E402
    D7SourceCase,
    derive_d7_case,
    validate_d7_case,
)

TEXT = "《差旅费管理办法》第五条规定：单次住宿费不超过 500 元，由财务部负责审批。"
DIGEST = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()


def _sample(**over):
    s = {
        "sample_id": "QA-D6-S0001",
        "corpus_id": "doc-abc#c1",
        "text": TEXT,
        "text_digest": DIGEST,
        "schema_version": "1.0",
        "gold_entities": [],
        "gold_relations": [],
        "provenance": {"domain": "hr"},
    }
    s.update(over)
    return s


def _ents():
    return [
        {"name": "《差旅费管理办法》", "type": "POLICY", "span": [0, 9]},
        {"name": "单次住宿费不超过 500 元", "type": "LIMIT", "span": [15, 29]},
        {"name": "财务部", "type": "ORG", "span": [31, 34]},
    ]


# ===== D6 词表口径 =====

def test_vocab_alignment_r15_4():
    assert len(ENTITY_TYPES) == 14  # 13 + OTHER
    assert "OTHER" in ENTITY_TYPES
    assert len(RELATION_TYPES) == 10  # 9 + OTHER_REL（R15-4 以表格为准）
    assert "OTHER_REL" in RELATION_TYPES


# ===== D6 校验 =====

def test_valid_annotation_passes():
    issues = validate_d6_sample(_sample(), annotations=_ents())
    assert not any("gold_entities" in i or "span" in i for i in issues), issues


def test_digest_mismatch_detected():
    issues = validate_d6_sample(_sample(text_digest="0" * 64), annotations=_ents())
    assert any("text_digest" in i for i in issues)


def test_span_readback_mismatch_detected():
    bad = _ents()
    bad[0] = {"name": "错的名字", "type": "POLICY", "span": [0, 9]}
    issues = validate_d6_sample(_sample(), annotations=bad)
    assert any("span 回读" in i for i in issues)


def test_out_of_vocab_type_detected():
    bad = _ents()
    bad[0] = {"name": "《差旅费管理办法》", "type": "MONEY", "span": [0, 9]}
    issues = validate_d6_sample(_sample(), annotations=bad)
    assert any("词表" in i for i in issues)


def test_dangling_relation_detected():
    rels = [{"head": "不存在的实体", "tail": "财务部", "type": "APPLIES_TO"}]
    sample = _sample(gold_relations=rels)
    issues = validate_d6_sample(sample, annotations=_ents())
    assert any("悬空" in i for i in issues)


def test_endpoint_type_constraint_detected():
    # POLICY -[BELONGS_TO]-> ORG 违反 §3.6.2（BELONGS_TO 头须 PERSON/ORG/ROLE）
    ents = _ents()
    rels = [{"head": "《差旅费管理办法》", "tail": "财务部", "type": "BELONGS_TO"}]
    sample = _sample(gold_relations=rels)
    issues = validate_d6_sample(sample, annotations=ents)
    assert any("头尾约束" in i for i in issues)


def test_valid_relation_passes():
    rels = [
        {"head": "《差旅费管理办法》", "tail": "单次住宿费不超过 500 元", "type": "GOVERNS"},
        {"head": "《差旅费管理办法》", "tail": "财务部", "type": "APPLIES_TO"},
    ]
    sample = _sample(gold_relations=rels)
    issues = validate_d6_sample(sample, annotations=_ents())
    assert not any("约束" in i or "悬空" in i for i in issues), issues


def test_other_ratio_flag():
    # 3 实体中 1 个 OTHER = 33% > 30% 触发；4 实体 1 个 = 25% 不触发（边界在测试值内验证）
    ents = _ents()[:2] + [{"name": "审批", "type": "OTHER", "span": [36, 38]}]
    issues = validate_d6_sample(_sample(), annotations=ents)
    assert any("OTHER 占比" in i for i in issues)
    ents2 = _ents() + [{"name": "审批", "type": "OTHER", "span": [36, 38]}]
    issues2 = validate_d6_sample(_sample(), annotations=ents2)
    assert not any("OTHER 占比" in i for i in issues2)


def test_unannotated_flagged():
    issues = validate_d6_sample(_sample(), annotations=None)
    assert any("未标注" in i for i in issues)


# ===== D7 派生与血缘 =====

def _d1_source():
    return D7SourceCase(
        case_id="QAD1-0001", dataset_id="QA-D1", revision="r2",
        question="某保险产品涵盖哪三种先进疗法？",
        gold_doc_ids=["insurance-98408a17e7eb1dd597a9f988"],
        answer_points=["质子重离子", "硼中子俘获", "光免疫疗法"],
        gold_spans=["覆盖以下三种先进疗法："],
        paraphrases=["三种先进疗法分别是什么？"],
        source_path="98689/QA-D1_全部题目_最新完整版.jsonl",
        source_enum="synthetic",  # 105097-蔡①：已确认模型生成路径——顶层 source 映射 synthetic
    )  # 102886 契约：源未显式登记 K（None）——K 由规则核对补齐，显式 K 与规则不一致即报错


def test_derive_single_source_gold_verbatim():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions={"QA-D1": "82题集@98689链"}, evaluation_k=5)
    assert rec["source_case_ids"] == ["QAD1-0001"]
    assert rec["gold_doc_ids"] == src.gold_doc_ids
    assert rec["answer_points"] == src.answer_points
    assert rec["source_dataset_mix"] == {"QA-D1": 1.0}
    assert rec["primary_source_dataset"] == "QA-D1"
    assert rec["metadata"]["diagnostic"] is True
    assert not validate_d7_case(rec, {"QAD1-0001": src})


def test_cross_union_rejected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions={}, evaluation_k=5)
    rec["source_case_ids"] = ["QAD1-0001", "QAD1-0002"]  # 跨题并集
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("单元素" in i or "不可解析" in i for i in issues)


def test_gold_drift_rejected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions={}, evaluation_k=5)
    rec["gold_doc_ids"] = ["other-doc"]
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("gold_doc_ids" in i for i in issues)


def test_mix_not_summing_one_rejected():
    src = _d1_source()
    rec = derive_d7_case(src, source_dataset_versions={}, evaluation_k=5)
    rec["source_dataset_mix"] = {"QA-D1": 0.6, "QA-D2": 0.6}
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("加和" in i for i in issues)


def test_missing_k_rejected():
    # 102886：派生层 K 由规则核对补齐（规则即缺省）；缺失仅当记录被剥空时出现
    src = _d1_source().model_copy(update={"evaluation_k": None})
    rec = derive_d7_case(src, source_dataset_versions={}, evaluation_k=5)
    rec["evaluation_k"] = None
    issues = validate_d7_case(rec, {"QAD1-0001": src})
    assert any("evaluation_k" in i for i in issues)


def test_explicit_k_conflict_rejected_102886():
    # 显式 K 与规则值不一致 → 报错（不静默沿用任一值）
    src = _d1_source().model_copy(update={"evaluation_k": 10})
    with pytest.raises(Exception):
        derive_d7_case(src, source_dataset_versions={}, evaluation_k=5)
    issues = validate_d7_case(
        dict(derive_d7_case(src.model_copy(update={"evaluation_k": None}),
                            source_dataset_versions={}, evaluation_k=5),
             evaluation_k=7),
        {"QAD1-0001": src.model_copy(update={"evaluation_k": None})})
    assert any("⑥" in i for i in issues)


def test_latest_revision_rejected():
    with pytest.raises(Exception):
        D7SourceCase(
            case_id="QAD1-0001", dataset_id="QA-D1", revision="latest=r2",
            question="q", gold_doc_ids=["d"],
        )


def test_non_source_dataset_rejected():
    with pytest.raises(Exception):
        D7SourceCase(
            case_id="QAD5-0001", dataset_id="QA-D5", revision="r1",
            question="q", gold_doc_ids=["d"],
        )
