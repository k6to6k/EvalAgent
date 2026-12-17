# -*- coding: utf-8 -*-
"""105341 单测：d3_mining 找题与冻结前检查入口（夹具自包含，零模型调用）。

覆盖：
- P1 B 自足三条程序路径（判据片段在 B / 定义段涵摄题面 / 引用条款重复幅度）
- P1b A 自足（书名号自引不误伤——0015 复核教训）
- P2 题面泄露 / P3 证据逐字（空白归一化口径）
- P5 边界适用依据（全角Ａ=半角 A 归一；结论值≠边界值放行）
- P6 事件时点不相容
- RuleChainRegistry 独立链/变体计数
- freeze_specs 双门（程序 pass+人工 keep 才冻结；pending 不冻结）
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    BridgeChain,
    RuleChainRegistry,
    check_a_self_sufficiency,
    check_b_self_sufficiency,
    check_boundary_basis,
    check_leakage,
    check_temporal_compatibility,
    check_verbatim,
    canonical_law_name,
    doc_main_title,
    freeze_specs,
    pre_freeze_checks,
)

DOC_A = (
    "# 甲办法\n第一条 定义。\n第二条 扰乱行为，是指不听从机组人员指示，"
    "从而扰乱航空器内良好秩序的行为。\n第三条 下列情形按乙规定处理。"
)
DOC_B = (
    "# 乙规定\n第九条 航空器上发生的扰乱行为情况，企业应当每月向主管部门报告；"
    "依照《甲办法》第二条处罚的，处2万元以上4万元以下的罚款。"
)
DOCS = {"doc-a": DOC_A, "doc-b": DOC_B}


def _task(**over):
    t = {
        "task_id": "T", "question": "某航班旅客在客舱打架斗殴、不听机组成员劝阻。"
                                    "企业应当如何处理？",
        "doc_a_id": "doc-a", "doc_b_id": "doc-b",
        "hop1": {"sub_question": "该行为属何种性质？",
                 "evidence_span": "第二条 扰乱行为，是指不听从机组人员指示，"
                                  "从而扰乱航空器内良好秩序的行为。",
                 "step_result": "该行为属航空器上的扰乱行为"},
        "hop2": {"sub_question": "扰乱行为情况企业应如何报告？",
                 "evidence_span": "第九条 航空器上发生的扰乱行为情况，"
                                  "企业应当每月向主管部门报告；",
                 "step_result": "每月报告"},
        "bridge_anchor": ["扰乱行为"],
    }
    t.update(over)
    return t


def test_p1a_b_contains_a_criterion_fragment():
    """hop1 判据片段（≥12 连续字）在 B 全文 → hard 拦。"""
    t = _task()
    t["hop1"]["evidence_span"] = "第二条 扰乱行为，是指不听从机组人员指示，从而扰乱航空器内良好秩序的行为。"
    # B 无该句 → 不拦；把 hop1 证据换成 B 内存在的文本 → 拦
    t["hop1"]["evidence_span"] = "航空器上发生的扰乱行为情况，企业应当每月向主管部门报告"
    issues = check_b_self_sufficiency(t, DOCS)
    assert any(i["gate"] == "P1" and i["level"] == "hard" for i in issues)


def test_p1b_definition_covers_question_facts():
    """定性型桥键在 B 有定义句且题面事实 bigram 重叠≥3 → hard 拦（民航四题根源）。

    题面与真实 105312 民航题同构（重叠 bigram：不听/机组/人员…）。
    """
    t = _task()
    t["question"] = ("某航班飞行期间两名旅客在客舱打架斗殴、寻衅滋事，不听机组人员劝阻。"
                     "就该事件企业应当如何处理？")
    # B 内含「扰乱行为，是指」定义段 + 题面「不听机组人员」与定义重叠
    docs = {"doc-a": DOC_A, "doc-b": DOC_B + "\n第十条 扰乱行为，是指在民用机场或在航空器上"
                                        "不遵守规定，或不听从机场工作人员或机组人员指示，"
                                        "从而扰乱机场或航空器内良好秩序的行为。"}
    issues = check_b_self_sufficiency(t, docs)
    assert any("定义段" in i["reason"] for i in issues if i["gate"] == "P1")


def test_p1c_reference_clause_duplicated():
    """引用型桥：B 引用句条款窗内已写明幅度且 hop1（A 条文）同含幅度
    → hard 拦（航班正常→机场条例型；105439 起 A 无幅度不拦）。"""
    t = _task()
    t["hop1"]["evidence_span"] = ("第九十条 违规的，处2万元以上4万元以下的罚款；"
                                  "并责令限期改正")
    t["chain"] = {"bridge_source": "explicit_reference",
                  "b_consume": "依照《甲办法》第二条处罚的"}
    issues = check_b_self_sufficiency(t, DOCS)
    assert any("处置幅度" in i["reason"] for i in issues if i["gate"] == "P1")


def test_p1a_book_title_not_counted():
    """书名号内文本（法规名）不参与片段提取——A 含 hop2 引用句的书名自引不误伤。"""
    t = _task()
    # hop2 证据含《甲办法》书名，A 的标题/公布令含同一书名 → 不应判 A 自足
    t["hop2"]["evidence_span"] = "违反《甲办法》第二条规定的，依照该条处罚"
    assert check_a_self_sufficiency(t, DOCS) == []


def test_p2_leakage_and_p3_verbatim_ws_normalized():
    t = _task()
    t["question"] = "该行为属Ｂ级吗？"          # 泄露等级值
    assert check_leakage(t)[0]["gate"] == "P2"
    t2 = _task()
    t2["hop1"]["evidence_span"] = "第二条 扰乱行为，是指 不听从机组人员指示"  # 空白差异
    assert check_verbatim(t2, DOCS) == []
    t3 = _task()
    t3["hop1"]["evidence_span"] = "第二条 不存在的证据文本"
    assert check_verbatim(t3, DOCS)[0]["gate"] == "P3"


def test_p5_boundary_value_normalization():
    """全角Ａ级=半角 A 级（NFKC）：hop1 结论恰为边界值且无含本级依据 → hard 拦；
    结论值≠边界值（Ｂ级 vs Ａ级以下）→ 放行。"""
    base = _task()
    base["hop1"]["step_result"] = "考核等级为Ａ级"
    base["hop2"]["sub_question"] = "考核等级为Ａ级是否属『A级以下』禁止情形？"
    base["hop2"]["evidence_span"] = "第九条 航空器上发生的扰乱行为情况，企业应当每月向主管部门报告；"
    assert check_boundary_basis(base, DOCS)[0]["gate"] == "P5"
    b5 = _task()
    b5["hop1"]["step_result"] = "考核等级为Ｂ级"
    b5["hop2"]["sub_question"] = "考核等级为Ｂ级是否属『A级以下』禁止情形？"
    b5["hop2"]["evidence_span"] = base["hop2"]["evidence_span"]
    assert check_boundary_basis(b5, DOCS) == []


def test_p6_temporal_conflict():
    t = _task()
    t["hop1"]["evidence_span"] = "（二）航班延误是指实际到港挡轮挡时间晚于计划到港时间超过15分钟"
    t["hop1"]["sub_question"] = "该情形是否构成航班延误？"
    t["hop2"]["evidence_span"] = "始发站应退还全部票款"
    t["hop2"]["sub_question"] = "延误时始发站退票如何处理？"
    issues = check_temporal_compatibility(t, DOCS)
    assert issues and issues[0]["gate"] == "P6"


def test_registry_and_freeze_double_gate():
    reg = RuleChainRegistry()
    chain = BridgeChain(chain_id="C1", a_doc_id="doc-a", b_doc_id="doc-b",
                        bridge_source="explicit_reference", a_yields="y",
                        a_criterion="c", b_consume="b", bridge_key="k")
    reg.register(chain)
    var = BridgeChain(chain_id="C1-v1", a_doc_id="doc-a", b_doc_id="doc-b",
                      bridge_source="explicit_reference", a_yields="y",
                      a_criterion="c", b_consume="b2", bridge_key="k",
                      variant_of="C1")
    reg.register(var, "换行为项")
    assert reg.independent_chain_count() == 1
    assert reg.report()["variants"] == {"C1": ["C1-v1:换行为项"]}

    good = _task(task_id="G")
    good["manual_review"] = {"verdict": "keep", "reason": "复核通过"}
    # hop1 证据不在 B（正常链向）→ 程序 pass
    good["hop1"]["evidence_span"] = "第二条 扰乱行为，是指不听从机组人员指示，从而扰乱航空器内良好秩序的行为。"
    out = freeze_specs([good], DOCS, reg)
    assert [f["task_id"] for f in out["frozen"]] == ["G"]
    # 人工 pending 不冻结（105338 T6 口径）
    pending = _task(task_id="P")
    pending["hop1"]["evidence_span"] = good["hop1"]["evidence_span"]
    pending["manual_review"] = {"verdict": "pending", "reason": "边界待审"}
    out2 = freeze_specs([pending], DOCS, reg)
    assert not out2["frozen"] and out2["eliminated"][0]["stage"] == "manual-pending"
    # 程序 pass 但无人工判定 → 不得冻结（人工判定是必要条件）
    noreview = _task(task_id="N")
    noreview["hop1"]["evidence_span"] = good["hop1"]["evidence_span"]
    out3 = freeze_specs([noreview], DOCS, reg)
    assert not out3["frozen"]


def test_pre_freeze_verdict_aggregation():
    t = _task()
    t["question"] = "该行为属Ｂ级吗？"   # P2 hard
    r = pre_freeze_checks(t, DOCS)
    assert r["verdict"] == "reject" and r["hard"]
    t2 = _task()
    t2["hop1"]["evidence_span"] = "第二条 扰乱行为，是指不听从机组人员指示，从而扰乱航空器内良好秩序的行为。"
    r2 = pre_freeze_checks(t2, DOCS)
    assert r2["verdict"] in ("pass", "manual")


def test_p1c_amount_bearing_chain_not_flagged():
    """幅度承载链（A 无幅度、B 幅度唯一来源，105439 N10 型）不被 P1(c) 误伤；
    A 条文同含幅度时（真重复）仍拦。"""
    t = _task()
    t["hop1"] = {"sub_question": "该行为构成何条违法情形？",
                 "evidence_span": "第四十三条 安全设施未经验收擅自投入生产的，"
                                  "责令停止生产并处以罚款",
                 "step_result": "构成第四十三条情形，处以罚款（无幅度）"}
    t["chain"] = {"bridge_source": "explicit_reference",
                  "b_consume": "依照《甲办法》第二条处罚的"}
    # A(hop1)无幅度 → B 窗内幅度是承载非重复 → 不拦
    assert check_b_self_sufficiency(t, DOCS) == []
    t2 = _task()
    t2["hop1"] = {"sub_question": "该行为如何处理？",
                  "evidence_span": "第九条 违规的处2万元以上4万元以下的罚款",
                  "step_result": "处2万~4万罚款"}
    t2["chain"] = {"bridge_source": "explicit_reference",
                   "b_consume": "依照《甲办法》第二条处罚的"}
    # A 条文含幅度 → B 重复 → 拦
    assert any("处置幅度" in i["reason"] for i in check_b_self_sufficiency(t2, DOCS))


def test_program_review_false_positive_override():
    """P1/P1b 通用短语假阳性可经 program_review 逐条翻案（带 note 可审计）；
    P2 等硬事实检查不可翻案。"""
    from openkb_eval.datasets.builder.s2_generate.d3_mining import freeze_specs
    reg = RuleChainRegistry()
    reg.register(BridgeChain(chain_id="C1", a_doc_id="doc-a", b_doc_id="doc-b",
                             bridge_source="explicit_reference", a_yields="y",
                             a_criterion="c", b_consume="b", bridge_key="k"))
    # hop1 证据在 A、B 两篇都逐字存在（通用行政短语），触发 P1(a) 假阳性
    docs2 = {"doc-a": DOC_A + "\n第三条 航空器上发生的扰乱行为情况，企业应当每月向主管部门报告。",
             "doc-b": DOC_B}
    t = _task(task_id="OV")
    t["hop1"]["evidence_span"] = "航空器上发生的扰乱行为情况，企业应当每月向主管部门报告"
    t["manual_review"] = {"verdict": "keep", "reason": "复核通过"}
    t["program_review"] = [{"gate": "P1", "match": "航空器上发生的扰乱行",
                            "verdict": "false-positive", "note": "通用短语复核"}]
    out = freeze_specs([t], docs2, reg)
    assert [f["task_id"] for f in out["frozen"]] == ["OV"]
    assert out["frozen"][0]["program_overrides"][0]["gate"] == "P1"
    # P2 不可翻案
    t2 = _task(task_id="P2X")
    t2["hop1"]["evidence_span"] = "第二条 扰乱行为，是指不听从机组人员指示，从而扰乱航空器内良好秩序的行为。"
    t2["question"] = "该行为属Ｂ级吗？"
    t2["manual_review"] = {"verdict": "keep", "reason": "x"}
    t2["program_review"] = [{"gate": "P2", "match": "Ｂ级", "verdict": "false-positive",
                             "note": "尝试翻案"}]
    out2 = freeze_specs([t2], DOCS, reg)
    assert not out2["frozen"] and out2["eliminated"][0]["stage"] == "program"


def test_doc_main_title_issue_extraction():
    """印发类通知取《被印发名》；正文引用的书名不再误当标题（105341 教训）。"""
    issued = "# 中山市人民政府关于印发《中山市网约车实施细则》的通知\n正文"
    assert doc_main_title(issued) == "中山市网约车实施细则"
    body_ref = "# 社会消防技术服务管理规定 依据《中华人民共和国消防法》制定"
    assert doc_main_title(body_ref) == "社会消防技术服务管理规定"


def test_doc_main_title_implementation_regulations():
    """「实施条例/实施细则」不被短后缀「法」截断（105413 修——药品管理法
    实施条例曾被截成「药品管理法」，与本体法同名造成 A/B 定位互换）。"""
    assert doc_main_title("# 中华人民共和国药品管理法实施条例\n正文") == \
        "中华人民共和国药品管理法实施条例"
    assert doc_main_title("# 中华人民共和国矿山安全法实施条例\n正文") == \
        "中华人民共和国矿山安全法实施条例"


def test_canonical_law_name():
    """别名归一：国名前缀/暂行试行后缀/全半角/空白（105413 修——46 对
    简称引用因精确匹配失败漏检）。"""
    assert canonical_law_name("中华人民共和国安全生产法") == canonical_law_name("安全生产法")
    assert canonical_law_name("网络预约出租汽车经营服务管理暂行办法") == \
        canonical_law_name("网络预约出租汽车经营服务管理办法")
    assert canonical_law_name("消费者权益保护法") != canonical_law_name("消费者权益保护法实施条例")
    assert canonical_law_name("中华人民共和国广告法") == "广告法"
