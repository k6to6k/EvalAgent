# -*- coding: utf-8 -*-
"""109545：D3 桥接消费门回归（确认反例/正例，零模型调用）。

反例/正例文本取自 109514 实发任务的 bridge_key/a_criterion/b_consume
（d3_batch_final_109491.zip，逐字节摘录关键片段）。
"""
from __future__ import annotations

from openkb_eval.datasets.builder.s2_generate.d3_mining import (
    bridge_consumption_verdict)


def _t104():
    # SELF_SCOPED_APPLY：B 以「适用本规定…从重处理」自指适用
    return ("从重处理",
            "从重处理，是指在本办法规定的违规行为应当受到的责任追究处理幅度"
            "以内，给予较重的处理。",
            "幼儿园、特殊教育学校及其教职工违反保护职责，侵害在园、在校未成年"
            "人合法权益的，应当适用本规定从重处理。")


def _t098():
    # KEY_HYGIENE：桥键左粘「的」（残缺术语）
    return ("的生产经营单位",
            "本办法所称的生产经营单位，是指合法和非法从事生产或者经营活动的"
            "基本单元。",
            "（一）纳入企业财务管理体系的事业单位和事业单位附属独立核算的生"
            "产经营单位；")


def _t005():
    # HOMONYM_COMPOUND：键在 B 中仅以「资产评估报告使用人」复合词出现
    return ("使用人",
            "使用人，是指高层民用建筑的承租人和其他实际使用人，包括单位和个人。",
            "资产评估委托人或资产评估报告使用人对资产评估机构或资产评估专业"
            "人员的下列行为，可以进行投诉、举报。")


def _t212():
    # ENUM_MENTION：顿号夹持的枚举成员
    return ("天然气",
            "天然气，是指专门开采或者与原油同时开采的天然气。",
            "高温熔融金属运输专用路线应当避开煤气、氧气、氢气、天然气、水管"
            "等管道及电缆。")


def _t193():
    # ENUM_MENTION：「有关单位负责人和相关责任人员」并列
    return ("单位负责人",
            "单位负责人，是指单位法定代表人或者法律、行政法规规定代表单位行"
            "使职权的主要负责人。",
            "由民航地区管理局予以警告并处以罚款；造成恶劣后果的，并对有关单位"
            "负责人和相关责任人员依法给予行政处分。")


def _t190():
    # 正例：B 侧键为主语承担职责（消费定义成立）
    return ("单位负责人",
            "单位负责人，是指单位法定代表人或者法律、行政法规规定代表单位行"
            "使职权的主要负责人。",
            "行政单位的财务活动在单位负责人领导下，由单位财务部门统一管理。")


def _t124():
    # 正例：条款号剥离后出现即本体（键修饰行业名=合法消费）
    return ("民用爆炸物品",
            "本条例所称民用爆炸物品，是指用于非军事目的、列入民用爆炸物品品名"
            "表的各类火药、炸药。",
            "第三十七条民用爆炸物品生产企业安全生产费用应当用于以下支出。")


def _t161():
    # 正例：动词+键（加强合规管理）为合法消费
    return ("合规管理",
            "本办法所称合规管理，是指企业以有效防控合规风险为目的，以提升依"
            "法合规经营管理水平。",
            "加强合规管理，清理霸王条款，不得设立不合理的付款条件、时限。")


def _t219():
    # 正例：「石油天然气开采企业」行业名包含键
    return ("天然气",
            "天然气，是指专门开采或者与原油同时开采的天然气。",
            "石油天然气开采企业的储备油、地下储气库参照危险品储存企业执行。")


def test_confirmed_negatives_blocked():
    for name, fn, want in (
            ("T104", _t104, "SELF_SCOPED_APPLY"),
            ("T098", _t098, "KEY_HYGIENE"),
            ("T005", _t005, "HOMONYM_COMPOUND"),
            ("T212", _t212, "ENUM_MENTION"),
            ("T193", _t193, "ENUM_MENTION")):
        v = bridge_consumption_verdict(*fn())
        assert not v["passed"], f"{name} 应被拦截：{v}"
        assert want in v["reasons"], f"{name} 应含 {want}：{v}"


def test_confirmed_positives_pass():
    for name, fn in (("T190", _t190), ("T124", _t124),
                     ("T161", _t161), ("T219", _t219)):
        v = bridge_consumption_verdict(*fn())
        assert v["passed"], f"{name} 应放行：{v}"


def test_boilerplate_key_rejected():
    for key in ("在中华人民共和国境内", "法规和国家有关规定"):
        v = bridge_consumption_verdict(
            key, f"{key}的定义文本。", f"某些单位应当遵守{key}开展活动。")
        assert not v["passed"] and "KEY_HYGIENE" in v["reasons"]


def test_absent_key_still_evaluable():
    # 键不在 b_consume 中：无形态证据——不因门放行为强判定（仅跳过形态检查）
    v = bridge_consumption_verdict("从重处理", "从重处理，是指……", "无关文本。")
    assert v["passed"] and v["reasons"] == []


# ---- 109562 v2：新增稳定形态（源自 66 条未拦拒答的真实反例）----

def _t072():
    # TITLE_CITE：键仅出现于《…》书名号引用内
    return ("应急预案",
            "应急预案，是指为有效应对突发事件而预先制定的行动计划方案。",
            "本办法所指突发环境事件，依据《国家突发环境事件应急预案》确定。")


def _t111():
    # CRIME_NAME：键后紧跟「罪」构成罪名
    return ("责任事故",
            "本办法所称责任事故，是指对事故发生负有责任的生产安全事故。",
            "依照刑法关于重大责任事故罪或者其他罪的规定，依法追究刑事责任。")


def _t170():
    # ROLE_LIST：程序句式多角色列举（「经…、单位负责人同意」）
    return ("单位负责人",
            "单位负责人，是指单位法定代表人或者法律、行政法规规定代表单位行"
            "使职权的主要负责人。",
            "经任免机关、单位负责人同意，由承办部门对需要调查处理的问题线索"
            "进行初步核实。")


def _t192():
    # ROLE_LIST：罚则句式多角色并列（对单位负责人、主管人员…依法给予）
    return ("单位负责人",
            "单位负责人，是指单位法定代表人或者法律、行政法规规定代表单位行"
            "使职权的主要负责人。",
            "虚报、瞒报的，对单位负责人、直接负责的主管人员和其他直接责任人"
            "员依法给予降级处分。")


def _t025():
    # ENUM_MENTION（v2 扩展）：「技术负责人、项目负责人或者消防安全管理人」
    return ("项目负责人",
            "项目负责人，是指全面负责项目管理工作的责任人。",
            "担任技术负责人、项目负责人或者消防安全管理人。")


def test_v2_new_negative_forms_blocked():
    for name, fn, want in (
            ("T072", _t072, "TITLE_CITE"),
            ("T111", _t111, "CRIME_NAME"),
            ("T170", _t170, "ROLE_LIST"),
            ("T192", _t192, "ROLE_LIST"),
            ("T025", _t025, "ENUM_MENTION")):
        v = bridge_consumption_verdict(*fn())
        assert not v["passed"], f"{name} 应被拦截：{v}"
        assert want in v["reasons"], f"{name} 应含 {want}：{v}"


def test_v2_confirmed_positives_still_pass():
    # 109545 确认正例在 v2 下必须原样通过（回归护栏）
    for name, fn in (("T190", _t190), ("T124", _t124),
                     ("T161", _t161), ("T219", _t219)):
        v = bridge_consumption_verdict(*fn())
        assert v["passed"], f"{name} 在 v2 下应继续放行：{v}"
