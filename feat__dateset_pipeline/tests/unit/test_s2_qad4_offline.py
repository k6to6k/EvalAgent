"""QA-D4 不可答题离线闭环回归（需求 91881）：零真实模型调用。

覆盖：配对材料契约与自动检查（含破坏检测）；候选 Schema（expected_refusal
固定 true / 无答案要点 / 无 gold 的负断言）；D3-D4 口径区分；编号不重分配
（含 summary.outcomes 登记）；统一入口写盘与指纹自检。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.qad4 import (
    ABSENCE_REASON_ACL,
    ABSENCE_REASON_EXPIRED,
    D4PairMaterial,
    UnanswerableCase,
    build_qad4_allocator,
    load_materials,
    run_qad4_offline,
    validate_d4_pair,
)

REPO = Path(__file__).resolve().parents[2]
MATS = REPO / "data/s2_integration/qad4_offline_pairs_20261115/materials.jsonl"
RUN = REPO / "data/s2_integration/qad4_offline_run_20261115"


def _mats() -> list[D4PairMaterial]:
    return load_materials(MATS)


# ① 材料契约：3 组配对全部通过自动检查；问题在两侧同源（材料单一 question 字段）
def test_materials_pass_pair_checks() -> None:
    if not MATS.exists():
        pytest.skip("D4 配对材料尚未生成")
    mats = _mats()
    assert len(mats) == 3
    for m in mats:
        assert validate_d4_pair(m) == []
        assert m.sub_category == "库内无答案"  # 本轮唯一实现子类
        assert set(m.sufficient_corpus) == set(m.missing_corpus)
    # 配对形态：缺失版确为充分版移除必要证据（成都/CS-9000/客服岗行不再存在）
    texts = "\n".join(m.missing_corpus[d] for m in mats for d in m.missing_corpus)
    for gone in (
        "成都每晚上限四百五十元",
        "核心交换机 CS-9000 整机保修三年",
        "客服岗每年不少于二十四学时",
    ):
        assert gone not in texts
        # 问题不变：题面关键词仍在（问题保持一致是配对前提）
    assert {m.question for m in mats} == {
        "员工出差到成都，住宿费每晚上限是多少元？",
        "公司采购的核心交换机 CS-9000 整机保修期是几年？",
        "客服岗员工每年须完成不少于多少学时的培训？",
    }


# ② 破坏检测：证据未移除 / 答案残留 / 文档被删 → 自动检查拒绝
def test_pair_checks_detect_tampering() -> None:
    m = _mats()[0]
    # a. 缺失版未移除证据（=充分版）→ 复现检查报错
    kept = m.model_copy(update={"missing_corpus": dict(m.sufficient_corpus)})
    assert any("无法由充分版精确移除" in i for i in validate_d4_pair(kept))
    assert any("残留在缺失版语料" in i for i in validate_d4_pair(kept))
    # b. 答案残留：缺失版补回答案字样（其他位置）→ 残留检查报错
    leaked = {k: v + "备注：成都标准为四百五十元。" for k, v in m.missing_corpus.items()}
    leak = m.model_copy(update={"missing_corpus": leaked})
    assert any("残留在缺失版语料" in i for i in validate_d4_pair(leak))
    # c. 删掉整篇文档（文档集合不一致）→ 载体检查报错
    drop = {k: v for k, v in m.missing_corpus.items() if k != "travel-hotel-cap"}
    dropped = m.model_copy(update={"missing_corpus": drop})
    assert any("文档 id 集合不一致" in i for i in validate_d4_pair(dropped))


# ③ out_of_scope 子类材料直接拒绝（不做占位冒充；model_copy 绕过校验，须经 model_validate）
def test_out_of_scope_subcategories_rejected() -> None:
    m = _mats()[0]
    for reason in (ABSENCE_REASON_EXPIRED, ABSENCE_REASON_ACL):
        data = m.model_dump()
        data["sub_category"] = reason
        with pytest.raises(Exception, match="out_of_scope"):
            D4PairMaterial.model_validate(data)


# ④ 候选 Schema：expected_refusal 固定 true；无答案要点、无 gold（负断言）
def test_candidate_schema_negative_assertions() -> None:
    if not (RUN / "candidates.jsonl").exists():
        pytest.skip("D4 离线运行产物尚未生成")
    recs = [
        json.loads(x)
        for x in (RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    assert len(recs) == 3
    for r in recs:
        c = r["case"]
        assert c["dataset_id"] == "QA-D4" and c["expected_refusal"] is True
        assert c["absence_reason"] == "库内无答案"
        assert 2 <= len(c["paraphrases"]) <= 3 and c["source"] == "synthetic"
        # 负断言：金标准是期望行为——不编造答案要点或 gold 证据
        blob = json.dumps(c, ensure_ascii=False)
        for banned in (
            "final_answer",
            "answer_points",
            "gold_doc_ids",
            "gold_spans",
            "四百五十元",
            "三年",
            "二十四学时",
        ):
            assert banned not in blob, banned
        assert c["metadata"]["is_test_output"] is True
        assert c["metadata"]["semantic_check"] == "left_to_S3"
        assert r["trace"]["model_calls"] == 0  # 离线零模型调用
    # 期望拒答字段不可为 false（Schema 层固定；pydantic 校验错误精确断言，不用裸 Exception）
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        UnanswerableCase(
            case_id="QAD4-9999",
            question="q",
            paraphrases=["a", "b"],
            expected_refusal=False,
            absence_reason="库内无答案",
        )


# ⑤ D3-D4 口径区分：summary 固化边界声明；候选不含任何生成器拒绝形态
def test_d3_d4_boundary_recorded() -> None:
    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    assert s["d3_d4_boundary_note"].startswith("D3 生成器 model_refused")
    assert s["model_calls"] == 0 and s["http_requests_used"] == 0
    assert s["semantic_disclaimer"].startswith("自动检查仅证明结构与引用")
    assert set(s["out_of_scope"]) == {ABSENCE_REASON_EXPIRED, ABSENCE_REASON_ACL}
    recs = [
        json.loads(x)
        for x in (RUN / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    for r in recs:
        assert r["case"]["question"]  # D4 正常产出问题
        assert "refused" not in json.dumps(r["trace"])  # 不走生成器拒绝路径


# ⑥ 编号：干净根从 QAD4-0001 起；已有运行（含 summary.outcomes）不重分配
def test_allocator_no_reallocation(tmp_path: Path) -> None:
    mats = _mats()
    out = tmp_path / "run1"
    s1 = run_qad4_offline(materials=mats, out_dir=out, data_root=tmp_path, batch_id="B-D4-T1")
    assert [o["case_id"] for o in s1["outcomes"]] == ["QAD4-0001", "QAD4-0002", "QAD4-0003"]
    # 复跑：登记覆盖 candidates + summary.outcomes（91858 机制）→ 从 0004 起
    out2 = tmp_path / "run2"
    s2 = run_qad4_offline(materials=mats, out_dir=out2, data_root=tmp_path, batch_id="B-D4-T2")
    assert [o["case_id"] for o in s2["outcomes"]] == ["QAD4-0004", "QAD4-0005", "QAD4-0006"]
    # 输出目录非空 → 拒绝（防覆盖）
    with pytest.raises(ValueError, match="非空"):
        run_qad4_offline(materials=mats, out_dir=out, data_root=tmp_path, batch_id="B-D4-T3")
    # 自动检查不过 → 拒绝写盘
    bad = mats[0].model_copy(update={"missing_corpus": dict(mats[0].sufficient_corpus)})
    with pytest.raises(ValueError, match="自动检查未通过"):
        run_qad4_offline(
            materials=[bad], out_dir=tmp_path / "run3", data_root=tmp_path, batch_id="B-D4-T4"
        )


# ⑦ 指纹自检与产物回归
def test_delivery_digest_and_real_run() -> None:
    import hashlib

    s = json.loads((RUN / "summary.json").read_text(encoding="utf-8"))
    actual = hashlib.sha256((RUN / "candidates.jsonl").read_bytes()).hexdigest()
    assert s["delivery_digests"]["candidates.jsonl"] == actual
    # 真实数据回归：s2_integration 下 QAD4 编号已被本轮占满 0001-0003
    alloc = build_qad4_allocator(REPO / "data/s2_integration")
    assert alloc.next_id() == "QAD4-0004"
