# -*- coding: utf-8 -*-
"""110089 回归：D5 语义门（反例=已确认 7 形态；正例=维度齐备干净题）。"""
from __future__ import annotations

import pytest

from openkb_eval.datasets.builder.s2_generate.qad5_review_gates import (
    review_fact_evidence_binding, review_semantic_gates)

EV_ENUM = ("申报条件：（一）依法登记；（二）连续经营满2年；（三）上年营收"
           "不低于500万元；（四）无重大违法记录；（五）有完善管理制度。")
EV_PROCESS = "办理流程：第一步网上提交申请；第二步主管部门受理并审核；第三步公示5日；第四步发证。"
EV_NAME = "企业名称登记要求：企业名称不得超过52个字符，且应当使用规范汉字。"
EV_RATE = ("缴纳标准：每单0.07元；单笔低于1元的按0.01元收取；年度上限"
           "0.25元每单。")
EV_SUBJECT = "本项工作由市民政局负责组织实施，其他部门配合。"
EV_TITLE_SPAN = "附件2"


def codes(fs):
    return {f["code"] for f in fs}


def test_enum_leak_counterexample_0049():
    fs = review_semantic_gates(
        question="申报需要哪些条件？分别说明。",
        key_facts=["申报需要依法登记"], evidence_text=EV_ENUM)
    assert "DIM_ENUM_LEAK" in codes(fs)


def test_enum_positive_full_coverage():
    fs = review_semantic_gates(
        question="申报需要哪些条件？分别说明。",
        key_facts=["依法登记状态正常存续", "连续经营满2年以上",
                   "上年营收不低于500万元", "无重大违法失信记录",
                   "管理制度健全且执行有效"], evidence_text=EV_ENUM)
    assert not codes(fs)


def test_process_leak_counterexample_0028():
    fs = review_semantic_gates(
        question="办理流程是什么？",
        key_facts=["办理地点在服务大厅", "不收费"], evidence_text=EV_PROCESS)
    assert "DIM_PROCESS_LEAK" in codes(fs)


def test_process_positive():
    fs = review_semantic_gates(
        question="办理流程是什么？",
        key_facts=["第一步网上提交申请", "第二步受理审核", "第三步公示后发证"],
        evidence_text=EV_PROCESS)
    assert not codes(fs)


def test_hard_number_leak_0041():
    fs = review_semantic_gates(
        question="企业名称有什么要求？命名规范是什么？",
        key_facts=["应使用规范汉字"], evidence_text=EV_NAME)
    assert "HARD_NUMBER_LEAK" in codes(fs)


def test_hard_number_leak_0044_reverse_rate():
    fs = review_semantic_gates(
        question="平台企业缴纳保障费的条件和标准是什么？",
        key_facts=["每单0.07元", "年度上限0.25元每单"], evidence_text=EV_RATE)
    assert "HARD_NUMBER_LEAK" in codes(fs)


def test_hard_number_positive_covered():
    fs = review_semantic_gates(
        question="企业名称有什么要求？",
        key_facts=["名称不得超过52个字符", "应使用规范汉字"],
        evidence_text=EV_NAME)
    assert "HARD_NUMBER_LEAK" not in codes(fs)


def test_subject_overbroad_0036():
    fs = review_semantic_gates(
        question="这项工作由哪个部门负责？",
        key_facts=["由市民政局等部门负责组织实施"],
        evidence_text=EV_SUBJECT)
    assert "SUBJECT_SCOPE_OVERBROAD" in codes(fs)


def test_subject_positive_single():
    fs = review_semantic_gates(
        question="这项工作由哪个部门负责？",
        key_facts=["由市民政局负责组织实施，其他部门配合"],
        evidence_text=EV_SUBJECT)
    assert not codes(fs)


def test_span_anchor_suspect_0037():
    fs = review_semantic_gates(
        question="依据哪份附件？", key_facts=["依据附件2"],
        evidence_text=EV_PROCESS, evidence_spans=[EV_TITLE_SPAN])
    assert "SPAN_ANCHOR_SUSPECT" in codes(fs)


def test_fact_evidence_binding():
    fs = review_fact_evidence_binding(
        ["费用为每单0.09元"], [EV_RATE])
    assert codes(fs) == {"FACT_EVIDENCE_UNBOUND"}


def test_fact_evidence_binding_positive():
    fs = review_fact_evidence_binding(
        ["每单0.07元；单笔低于1元按0.01元"], [EV_RATE])
    assert not fs


def test_bare_year_not_hard_number_110103():
    """A15 0026/0050/0063：裸年份（落款/背景）不作量值锚。"""
    ev = "北京市园林绿化局\n\n2025年11月26日\n\n本办法自2026年1月1日起实施。"
    fs = review_semantic_gates(
        question="信息变化录入时限（条件）有何规定？",
        key_facts=["企业相关信息发生变化的，应当自变化之日起20个工作日内录入"],
        evidence_text=ev)
    assert not codes(fs)


def test_entity_pass_on_fuzze_110103():
    """A15 0058：技术主体（ingress controller 负责）算已答主体。"""
    fs = review_semantic_gates(
        question="Ingress 的工作由谁负责完成？",
        key_facts=["ingress controller 负责完成 Ingress 的工作"],
        evidence_text="ingress controller 负责完成 Ingress 的工作。")
    assert "DIM_ENTITY_LEAK" not in codes(fs)


def test_process_single_anchor_pass_110103():
    """A15 0026/0033：单流程锚即视为已答（零锚才判未回答）。"""
    fs = review_semantic_gates(
        question="异议申请流程是如何规定的？",
        key_facts=["异议信息经公示后可以向市园林绿化局书面提出复核申请"],
        evidence_text="任何单位和个人发现已公布信用信息与事实不符时，"
                      "可以向市园林绿化局书面提出异议信息复核申请。")
    assert "DIM_PROCESS_LEAK" not in codes(fs)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
