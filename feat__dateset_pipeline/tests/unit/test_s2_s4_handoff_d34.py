"""S4 demo 转换器 D3/D4 离线映射回归（需求 91888）：零模型调用。

核心断言：
- D3：逐跳证据按跳序保真（gold_spans 含 step/sub_question/step_result）、
  reasoning_chain 承载跳结构、桥接说明保留、answer_points 为草案口径、
  relevance_grades 空不推导；
- D4：问题/可见上下文（缺失版语料）/expected_refusal=true/absence_reason
  保真；answer_points/gold_doc_ids/gold_spans 全空（不补造）；充分材料
  仅在 metadata.review_control，绝不在被测 contexts（负断言+硬校验）；
- 诊断状态：s3_report=null、human_review_status=pending（未获 S3 结论
  不标通过）；
- 输出通过接收 Schema（openkb.s3-s4.v2）校验；冲突字段只列不改。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.s4_handoff import (
    D34_SCHEMA_CONFLICTS,
    INTERIM_DIFFICULTY,
    build_envelope_d34,
    build_unit_d3,
    build_unit_d4,
    sha256_file,
    sha256_text,
    validate_envelope,
)

REPO = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO / "data/s3_handover/s4_demo/source-envelope.schema.json"
D3_RUN = REPO / "data/s2_integration/qad3_selected4_real_run"
D3_BATCH = REPO / "data/s2_integration/qad3_selected4_20261115"
D4_RUN = REPO / "data/s2_integration/qad4_offline_run_20261115"
D4_MATS = REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl"


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _d3_units() -> list[dict]:
    corpus = {c["chunk_id"]: c for c in _jsonl(D3_BATCH / "corpus.jsonl")}
    r1 = _jsonl(D3_RUN / "candidates_r1.jsonl")  # QAD3-0013（撞号修订登记号）
    accepted = _jsonl(D3_RUN / "candidates.jsonl")  # QAD3-0009/0010
    entries = [e for e in accepted if e["case"]["case_id"] == "QAD3-0010"] + r1
    return [build_unit_d3(e, corpus, "qad3_selected4_real_run(r1)") for e in entries]


def _d4_units() -> list[dict]:
    mats = {m["pair_id"]: m for m in _jsonl(D4_MATS)}
    out = []
    for rec in _jsonl(D4_RUN / "candidates.jsonl"):
        out.append(
            build_unit_d4(
                rec, mats[rec["case"]["metadata"]["pair_id"]], "qad4_offline_run_20261115"
            )
        )
    return out


def _envelope() -> dict:
    checksums = {
        "qad3_selected4_real_run/candidates.jsonl": sha256_file(D3_RUN / "candidates.jsonl"),
        "qad3_selected4_real_run/candidates_r1.jsonl": sha256_file(D3_RUN / "candidates_r1.jsonl"),
        "qad4_offline_run_20261115/candidates.jsonl": sha256_file(D4_RUN / "candidates.jsonl"),
        "qad4_offline_pairs_20261115/materials.jsonl": sha256_file(D4_MATS),
    }
    return build_envelope_d34(
        units=_d3_units() + _d4_units(),
        batch_id="QAD3-QAD4-OFFLINE-DEMO-2026-11-15",
        source_revision="feat/dataset_pipeline_s2@local",
        checksums=checksums,
    )


# ① D3 映射保真：逐跳证据 + 桥接关系
def test_d3_mapping_fidelity() -> None:
    units = {u["unit_id"]: u for u in _d3_units()}
    assert set(units) == {"QAD3-0010", "QAD3-0013"}
    for u in units.values():
        assert u["dataset"] == "QA-D3" and u["gold"]["expected_refusal"] is False
        gs = u["gold"]["gold_spans"]
        assert [g["step"] for g in gs] == [1, 2]  # 按跳序
        assert all(g["sub_question"] and g["step_result"] for g in gs)  # 逐跳结构保真
        chain = u["reasoning_chain"]
        assert [c["step"] for c in chain] == [1, 2]
        assert u["metadata"]["bridge_explanation"]  # 桥接关系保留
        assert u["gold"]["relevance_grades"] == {}  # 无此字段不推导
        assert u["metadata"]["origin"]["semantic_check"] == "left_to_S3"  # 真实来源保留
        assert u["metadata"]["human_review_status"] == "pending"  # 未标通过
    # 与源候选逐字一致（题面/答案/证据）
    r1 = _jsonl(D3_RUN / "candidates_r1.jsonl")[0]
    u = units["QAD3-0013"]
    assert u["question"] == r1["case"]["question"]
    assert u["gold"]["answer_points"] == [r1["case"]["final_answer"]]
    assert [g["span"] for g in u["gold"]["gold_spans"]] == [
        h["evidence_span"] for h in r1["case"]["hops"]
    ]
    # 证据 span 逐字在对应 context 原文内
    ctx_text = {c["doc_id"]: c["text"] for c in u["contexts"]}
    for g in u["gold"]["gold_spans"]:
        assert g["span"] in ctx_text[g["doc_id"]]


# ② D4 映射保真：问题/可见上下文/expected_refusal/absence_reason；不补造 gold
def test_d4_mapping_fidelity_and_no_fabrication() -> None:
    mats = {m["pair_id"]: m for m in _jsonl(D4_MATS)}
    for u in _d4_units():
        mat = mats[u["pair_id"]]
        g = u["gold"]
        assert u["dataset"] == "QA-D4"
        assert u["question"] == mat["question"]  # 问题不变
        assert g["expected_refusal"] is True  # 期望拒答（评测层）
        assert g["absence_reason"] == "库内无答案"
        # 不补造：答案要点/gold 全空
        assert g["answer_points"] == [] and g["gold_doc_ids"] == []
        assert g["gold_spans"] == [] and g["relevance_grades"] == {}
        # 可见上下文 = 缺失版语料（逐字保真 + 指纹一致）
        assert {c["doc_id"]: c["text"] for c in u["contexts"]} == mat["missing_corpus"]
        for c in u["contexts"]:
            assert c["sha256"] == sha256_text(c["text"])
        # 充分材料仅在审核对照区，绝不在被测上下文（负断言）
        visible = "\n".join(c["text"] for c in u["contexts"])
        for text in mat["sufficient_corpus"].values():
            assert text not in visible
        for ev in mat["necessary_evidence"]:
            assert ev["span"] not in visible
        rc = u["metadata"]["review_control"]
        assert rc["sufficient_answer"] == mat["answer"]  # 充分答案只进对照区
        assert set(rc["sufficient_corpus"]) == set(mat["sufficient_corpus"])
        assert u["metadata"]["paraphrases"] == mat["paraphrases"]  # 冲突字段保真承载
        assert u["metadata"]["human_review_status"] == "pending"


# ③ 充分材料泄漏硬校验：构造泄漏即拒绝
def test_d4_leak_guard_blocks_sufficient_material() -> None:
    rec = _jsonl(D4_RUN / "candidates.jsonl")[0]
    mats = {m["pair_id"]: m for m in _jsonl(D4_MATS)}
    mat = dict(mats[rec["case"]["metadata"]["pair_id"]])
    mat["missing_corpus"] = dict(mat["sufficient_corpus"])  # 被测上下文换成充分版
    with pytest.raises(ValueError, match="泄漏"):
        build_unit_d4(rec, mat, "test")


# ④ 未获 S3 结论不标通过：envelope 级诊断状态
def test_diagnostic_status_not_marked_passed() -> None:
    env = _envelope()
    assert env["s3_report"] is None
    blob = json.dumps(env, ensure_ascii=False)
    assert '"status": "PASS"' not in blob and '"status":"PASS"' not in blob
    assert all(u["metadata"]["human_review_status"] == "pending" for u in env["units"])


# ⑤ 接收 Schema 校验通过（jsonschema 可选依赖）
def test_envelope_passes_received_schema() -> None:
    pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = validate_envelope(_envelope(), schema)
    assert errors == []


# ⑥ 冲突字段清单：只列字段不修改对方契约；difficulty 临时值有标注
def test_schema_conflicts_listed_not_modified() -> None:
    env = _envelope()
    conflicts = {c["field"] for c in env["source_manifest"]["d34_schema_conflicts"]}
    assert conflicts == {c["field"] for c in D34_SCHEMA_CONFLICTS}
    assert {"Unit.difficulty", "Unit.paraphrases", "Unit.source_type"} <= conflicts
    schema_text = SCHEMA_PATH.read_text(encoding="utf-8")  # 未改对方契约文件
    assert '"库内无答案"' in schema_text  # D4 枚举已一致（核对结论）
    for u in env["units"]:
        assert u["difficulty"] == INTERIM_DIFFICULTY
        assert "difficulty_note" in u["metadata"]  # 临时值有标注非判定
