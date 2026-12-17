"""QA-D3 多跳离线原型回归（需求 88774）：零模型调用。

覆盖：结构校验（跳序/k 口径/gold 按跳序）、证据锚定、链式引用、
anti_pseudo_multihop（单材料泄露即拒）、leave-one-out、时间基准、
产物回归（3 样例全过 + 测试用途标注 + S1 缺口清单在册）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from openkb_eval.datasets.builder.s2_generate.qad3 import (
    Hop,
    MultiHopCase,
    validate_multihop,
)

REPO = Path(__file__).resolve().parents[2]
D3_OUT = REPO / "data/s2_integration/qad3_offline_proto_20261110"

DOCS = {
    "docA": "住宿费按城市等级限额：一线城市每晚不超过五百元。",
    "docB": "金额在五百元至两千元之间的，须经部门经理审批。金额超过五千元的，须经总经理审批。",
    "docC": "员工离职须提前三十个自然日提交书面辞职申请。",
}


def _case(**kw) -> MultiHopCase:
    base = dict(
        case_id="QAD3-0001",
        question="一线城市住宿 3 晚按上限报销，由谁审批？",
        hops=[
            Hop(
                step=1,
                hop_doc_id="docA",
                sub_question="一线 3 晚合计多少元？",
                evidence_span="一线城市每晚不超过五百元",
                step_result="3 晚合计一千五百元",
            ),
            Hop(
                step=2,
                hop_doc_id="docB",
                sub_question="一千五百元属于哪个审批档？",
                evidence_span="金额在五百元至两千元之间的，须经部门经理审批",
                step_result="一千五百元须经部门经理审批",
            ),
        ],
        final_answer="该笔报销金额为一千五百元，须经部门经理审批",
        gold_doc_ids=["docA", "docB"],
        gold_spans=[
            {"doc_id": "docA", "span": "一线城市每晚不超过五百元"},
            {"doc_id": "docB", "span": "金额在五百元至两千元之间的，须经部门经理审批"},
        ],
        evaluation_k=10,
    )
    base.update(kw)
    return MultiHopCase(**base)


# ① 合法 2 跳：全部校验通过
def test_valid_two_hop_passes() -> None:
    assert validate_multihop(_case(), DOCS) == []


# ② 结构：k 口径随跳数（2跳=10、3-4跳=20）；gold 按跳序；步号连续
def test_structure_guards() -> None:
    with pytest.raises(ValidationError, match="evaluation_k"):
        _case(evaluation_k=5)
    with pytest.raises(ValidationError, match="跳序"):
        _case(gold_doc_ids=["docB", "docA"])
    with pytest.raises(ValidationError):
        _case(case_id="QAD1-0001")


# ③ 证据锚定：span 不在对应文档 → 拒
def test_evidence_literal_guard() -> None:
    hops = [
        Hop(
            step=1,
            hop_doc_id="docA",
            sub_question="q",
            evidence_span="不存在的原文",
            step_result="一千五百元",
        ),
        Hop(
            step=2,
            hop_doc_id="docB",
            sub_question="一千五百元档？",
            evidence_span="金额在五百元至两千元之间的，须经部门经理审批",
            step_result="部门经理",
        ),
    ]
    issues = validate_multihop(_case(hops=hops), DOCS)
    assert any("evidence_span 不在" in i for i in issues)


# ④ 链式引用：下一跳不引用上一跳关键事实 → 判并列
def test_chain_reference_guard() -> None:
    hops = [
        Hop(
            step=1,
            hop_doc_id="docA",
            sub_question="一线 3 晚合计多少元？",
            evidence_span="一线城市每晚不超过五百元",
            step_result="3 晚合计一千五百元",
        ),
        Hop(
            step=2,
            hop_doc_id="docB",
            sub_question="五百至两千档由谁审批？",  # 未引用"一千五百元"
            evidence_span="金额在五百元至两千元之间的，须经部门经理审批",
            step_result="部门经理",
        ),
    ]
    issues = validate_multihop(_case(hops=hops), DOCS)
    assert any("疑似并列" in i for i in issues)


# ⑤ 字面泄露（91858 降级为提示）：最终答案句逐字出现于单 doc → 不再阻断，仅提示
def test_anti_pseudo_multihop_downgraded_to_hint() -> None:
    from openkb_eval.datasets.builder.s2_generate.qad3 import literal_leak_hints

    docs_leak = {**DOCS, "docB": DOCS["docB"] + "该笔报销金额为一千五百元，须经部门经理审批。"}
    # 阻断层不再报泄露（桥接题 hop2 证据句常含答案字面值，非拒收依据）
    assert validate_multihop(_case(), docs_leak) == []
    # 提示层保留检测能力（供 S3 复核单文档可答性）
    hints = literal_leak_hints(_case(), docs_leak)
    assert any("literal_leak_hint" in h and "逐字出现于" in h for h in hints)


# ⑥ leave_one_out：gold 文档不承载任何跳 → 拒（链条断即废）
def test_leave_one_out_guard() -> None:
    # 结构层先拒（gold 与跳序不符）；语义层用悬空 doc 验证 leave_one_out 报告
    with pytest.raises(ValidationError, match="跳序"):
        _case(gold_doc_ids=["docA", "docB", "docC"])
    # 直接构造绕过模型校验的场景：docC 悬空（手动放宽 gold 一致性）
    case = _case()
    case = case.model_copy(update={"gold_doc_ids": ["docA", "docB", "docC"]})
    issues = validate_multihop(case, DOCS)
    assert any("leave_one_out" in i for i in issues)


# ⑦ 时间计算必须带基准日期
def test_time_basis_guard() -> None:
    case = _case(question="某员工 2026 年 11 月 10 日提交辞职，其年假最迟须在哪个日期前用完？")
    issues = validate_multihop(case, DOCS)
    assert any("基准日期" in i for i in issues)
    case2 = _case(
        question="某员工 2026 年 11 月 10 日提交辞职，其年假最迟须在哪个日期前用完？",
        time_basis={"base_date": "2026-11-10"},
    )
    assert all("基准日期" not in i for i in validate_multihop(case2, DOCS))


# ⑧ 产物回归：3 样例零 issue、测试用途标注、S1 缺口清单在册、人工编写零模型
def test_offline_artifacts() -> None:
    cands = D3_OUT / "candidates.jsonl"
    if not cands.exists():
        pytest.skip("D3 离线样例尚未生成")
    recs = [json.loads(x) for x in cands.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(recs) == 3
    corpus = {}
    corpus_lines = (
        (REPO / "data/s2_integration/B-2026-11-02/input_snapshot/corpus.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    for line in corpus_lines:
        c = json.loads(line)
        corpus.setdefault(c["doc_id"], []).append(c["text"])
    corpus = {k: "\n".join(v) for k, v in corpus.items()}
    from openkb_eval.datasets.builder.s2_generate.qad3 import MultiHopCase as M

    for rec in recs:
        case = M.model_validate(rec["case"])
        assert validate_multihop(case, corpus) == []
        assert rec["case"]["metadata"]["is_test_output"] is True
        assert rec["trace"]["model_calls"] == 0
        assert rec["trace"]["build_method"] == "s2_offline_hand_authored"
        assert case.evaluation_k == 10  # 全部 2 跳
    s = json.loads((D3_OUT / "summary.json").read_text(encoding="utf-8"))
    assert s["model_calls"] == 0 and s["is_test_output"] is True
    assert len(s["s1_gaps_for_chenyu"]) == 3
    assert [c for c in s["cases"]] == ["QAD3-0001", "QAD3-0002", "QAD3-0003"]


# ===== 88834：语义复核修订版（r1 目录，旧 v1 保留）=====

R1_OUT = REPO / "data/s2_integration/qad3_offline_proto_20261110_r1"


# ⑨ r1：合成前提显式登记（限额≠实际金额；离职衔接为场景前提），不伪称原文
def test_r1_added_premise_registered() -> None:
    cands = R1_OUT / "candidates_r1.jsonl"  # 修订版存档名（不参与编号扫描，同 case 版本修订）
    if not cands.exists():
        pytest.skip("D3 r1 修订样例尚未生成")
    recs = [json.loads(x) for x in cands.read_text(encoding="utf-8").splitlines() if x.strip()]
    for rec in recs:
        md = rec["case"]["metadata"]
        assert md["added_premise"], rec["case"]["case_id"]  # 每例前提在册
        assert "合成测试前提" in md["added_premise"] or "场景前提" in md["added_premise"]
        # 金额链：限额依据与前提合成金额在 hop1 分层表述
        if "fin-travel" in rec["case"]["gold_doc_ids"][0]:
            assert "原文限额" in rec["case"]["hops"][0]["step_result"]
            assert "题面前提" in rec["case"]["hops"][0]["step_result"]
        # 时间链：final 按"原文规定 / 场景前提下"分层，不冒充制度
        if rec["case"]["case_id"] == "QAD3-0003":
            assert "十二月三十一日" in rec["case"]["final_answer"]  # 原文截止在案
            assert "题面前提" in rec["case"]["final_answer"]


# ⑩ r1：版本修订显式登记（v1 保留 + 同 case 修订链），结构层检查如实标注
def test_r1_revision_chain_and_structural_level() -> None:
    cands = R1_OUT / "candidates_r1.jsonl"
    if not cands.exists():
        pytest.skip("D3 r1 修订样例尚未生成")
    recs = [json.loads(x) for x in cands.read_text(encoding="utf-8").splitlines() if x.strip()]
    for rec in recs:
        chain = rec["trace"]["revision_chain"]
        assert [c["version"] for c in chain] == ["v1", "r1"]
        assert chain[0]["dir"] == "qad3_offline_proto_20261110" and chain[0]["git"] == "cb98700"
        assert "同 case 版本修订" in chain[1]["note"]
        assert rec["validation"]["checks_level"] == "structural_only"
        assert "语义不可答" in rec["validation"]["note"]  # 不夸大声明在案
    s = json.loads((R1_OUT / "summary.json").read_text(encoding="utf-8"))
    # S1 缺口措辞：数据供给需求，非契约能力缺失
    assert len(s["s1_needs"]) == 1
    assert "跨文档种子" in s["s1_needs"][0] and "桥接关系" in s["s1_needs"][0]
    assert "非契约能力缺失" in s["s1_needs"][0]
    assert "structural_only" in s["validation_level"]
    assert (D3_OUT / "candidates.jsonl").exists()  # v1 原样保留
    assert (R1_OUT / "candidates_r1.jsonl").exists() and not (R1_OUT / "candidates.jsonl").exists()


# ===== 88846 收口：QAD3-0003 阻断送验 + 金额链 S3 草案 + 历史登记声明 =====


# ⑪ QAD3-0003 标待语义复核、暂不送验；诊断记录与前提原样保留（不再修补）
def test_qad3_0003_blocked_pending_semantic_review() -> None:
    cands = R1_OUT / "candidates_r1.jsonl"
    if not cands.exists():
        pytest.skip("D3 r1 修订样例尚未生成")
    recs = [json.loads(x) for x in cands.read_text(encoding="utf-8").splitlines() if x.strip()]
    by_id = {r["case"]["case_id"]: r for r in recs}
    md = by_id["QAD3-0003"]["case"]["metadata"]
    assert md["semantic_review_status"] == "pending_human_semantic_review"
    assert md["submission_status"] == "blocked_not_for_verification"
    assert "不再以新增前提修补" in md["blocked_reason"]
    # 题面/推理链未改（收口动作不改样例本体）
    assert "十二月三十一日" in by_id["QAD3-0003"]["case"]["final_answer"]
    # 其余两例无此阻断标记
    for cid in ("QAD3-0001", "QAD3-0002"):
        assert "submission_status" not in by_id[cid]["case"]["metadata"]


# ⑫ 金额链 S3 草案：题面前提三要素（上限/晚数/按上限全额申请且无其他费用）
#     + 实际审批依据 + 档位边界歧义声明（歧义则阻断，不自行解释）
def test_s3_amount_chain_draft() -> None:
    draft = R1_OUT / "s3_draft_amount_chain.md"
    if not draft.exists():
        pytest.skip("S3 金额链草案尚未生成")
    text = draft.read_text(encoding="utf-8")
    for kw in ("住宿上限", "晚数", "按上限全额申请且无其他费用", "实际报销", "限额"):
        assert kw in text, kw
    assert "端点" in text and "未定义" in text  # 档位边界歧义如实声明
    assert "保留阻断" in text  # 不自行解释
    assert "QAD3-0001" in text and "QAD3-0002" in text
    assert "QAD3-0003" not in text.replace("qad3_offline_proto", "")  # 草案仅两条金额链


# ⑬ 历史登记声明：修订题 case_id/修订关系/非新分配号；编号框架未扩展
def test_r1_registry_note() -> None:
    s = json.loads((R1_OUT / "summary.json").read_text(encoding="utf-8"))
    note = s["case_id_registry_note"]
    assert note["case_ids"] == ["QAD3-0001", "QAD3-0002", "QAD3-0003"]
    assert "同 case_id 的版本修订" in note["revision_relation"]
    assert "不是新分配题号" in note["revision_relation"]
    assert "不因文件名脱离历史登记" in note["filename_note"]
    assert "编号框架未扩展" in note["framework_note"]
