# -*- coding: utf-8 -*-
"""D5 语义评审门（110089，S3 三批复核实测缺陷 → 入口级）。

四个确定性检查族（题面维度覆盖 / 要点证据绑定 / 主体归属宽度 / 硬数值
漏项），供 D5 正常入口（run_d5_gen）在解析通过后调用；命中即
SEMANTIC_GATE_RETURN（不组装候选、留 findings；门本身零额外模型调用，
该次发送仍按实际记账）。SPAN_ANCHOR_SUSPECT 仅用于离线复核路径。

形态来源（S3 103999 人工式语义复核确认的 19 题中已点名反例）：
- 维度整段遗漏（0028 流程全缺 / 0049 五项答一）→ ENUM/PROCESS 泄漏；
- 主体归属过宽（0036「等工作」并两局）→ SUBJECT_SCOPE_OVERBROAD；
- 硬性数值/时限漏项（0041 漏 52 字符 / 0044 漏反向费率）→
  HARD_NUMBER_LEAK / DIM_DEADLINE_LEAK；
- 证据定位错/答案错配（0037 span 锚裸标题 / 0062 例外答排序）→
  SPAN_ANCHOR_SUSPECT（span 过短/命中标题行）。
"""
from __future__ import annotations

import re
from typing import Callable

_NUM_UNIT = re.compile(r"\d+(?:\.\d+)?(?:个字符|字|天|日|日內|日内|个月|年|次|倍|%|元|万元|人|家|项)")
_DEADLINE_Q = re.compile(r"(多长时间|多.*时间|期限|时限|日内|几日|几日內|多少天|多长时间内)")
_PROCESS_Q = re.compile(r"(流程|程序|步骤|如何办理|怎么办理|怎样申请)")
_ENUM_Q = re.compile(r"(哪些|分别|各[自什么]?|包括哪|包含哪)")
_ENTITY_Q = re.compile(r"(哪个部门|哪些部门|谁|哪个机关|哪个单位|由.{0,6}负责)")
_LIST_ITEM = re.compile(r"(?:（[一二三四五六七八九十]+）|[一二三四五六七八九十]+、|\([0-9]+\)|（[0-9]+）|[0-9]+、)")
_SUBJECTS = re.compile(r"(局|委|办|厅|部|中心|管理局|委员会|政府|银行|公司|机构)")
_EVIDENCE_ENUM = re.compile(r"[、；]")

DIM_CODES = ("DIM_ENUM_LEAK", "DIM_PROCESS_LEAK", "DIM_DEADLINE_LEAK",
             "DIM_ENTITY_LEAK", "HARD_NUMBER_LEAK",
             "SUBJECT_SCOPE_OVERBROAD", "SPAN_ANCHOR_SUSPECT",
             "FACT_EVIDENCE_UNBOUND")


def _findings(code: str, detail: str) -> dict:
    return {"code": code, "detail": detail}


def review_semantic_gates(
    *,
    question: str,
    key_facts: list[str],
    evidence_text: str,
    evidence_spans: list[str] | None = None,
) -> list[dict]:
    """题面维度覆盖 + 要点证据绑定 + 主体宽度 + 硬数值漏项。"""
    v: list[dict] = []
    facts_txt = "\n".join(key_facts)
    ev = evidence_text or ""

    # ① 枚举维度：题问哪些/分别，证据列 N 项而要点过少
    if _ENUM_Q.search(question):
        n_ev = len(_LIST_ITEM.findall(ev))
        n_f = len({f for f in key_facts if len(f) >= 8})
        if n_ev >= 3 and n_f < 3:
            v.append(_findings(
                "DIM_ENUM_LEAK",
                f"题问枚举维度，证据列 {n_ev} 项而有效要点仅 {n_f} 条"
                "——维度整段遗漏（修 0049 五项答一/0028 形态）"))
    # ② 流程维度（110103 校准：单锚即可视为已答——A15 中 0026/0033 单步
    # 流程题被 <2 阈值误拦；零锚才判未回答）
    if _PROCESS_Q.search(question):
        seq = re.findall(r"(第[一二三四五]|先|再|随后|然后|经|提交|受理|审核|"
                         r"审批|公示|备案|注册|组织|初审|调度|创建|启动|报送)",
                         facts_txt)
        if not seq:
            v.append(_findings(
                "DIM_PROCESS_LEAK",
                "题问流程，要点无任何流程锚——流程维度未回答"
                "（修 0028 形态）"))
    # ③ 时限维度（110103 修复：要点锚正则补「个工作日」——0026 的
    # 「20个工作日内」原被漏匹配）
    if _DEADLINE_Q.search(question):
        if not re.search(r"\d+\s*(?:个工作日|工作日|天|日|日內|日内|个月|年)",
                         facts_txt) \
                and "期限" not in facts_txt and "时限" not in facts_txt:
            v.append(_findings(
                "DIM_DEADLINE_LEAK", "题问时限，要点无任何时限锚——时限漏项"))
    # ④ 主体维度（110103 校准：含「负责」即视为已给主体——0058 技术文档
    # 主体是 ingress controller，非政府机构词）
    if _ENTITY_Q.search(question):
        if not _SUBJECTS.search(facts_txt) and "负责" not in facts_txt:
            v.append(_findings(
                "DIM_ENTITY_LEAK", "题问主体（部门/谁），要点无主体词——主体漏项"))
    # ⑤ 硬数值漏项：证据中与题面同域的「不超过 N 单位」硬锚未被任何要点承载
    for m in re.finditer(r"(不超过|最多|至少|最少)?\s*(\d+(?:\.\d+)?)"
                         r"(个字符|字|天|日|个月|年|次|元|万元|%|家|项|人)", ev):
        anchor = m.group(0)
        if anchor in facts_txt:
            continue
        # 收紧（110089 回归调参；110103 按 A15 双通过集再校准）：
        # - 裸年份（2025年/2026年）非量值锚，跳过（A15 0026/0050/0063 误拦）；
        # - 金额类题面头词收窄到「缴纳/收费/费率/保费/基准额」（0048 问
        #   补贴投档核验、0061 问费用核算，其证据金额属未问子维度）；
        # - 期限类锚句含「有效期/持续/届满」的属存续期而非办理时限，跳过
        #   （0026 的「有效期为5年」误拦）。
        if re.fullmatch(r"(?:19|20)\d{2}年", anchor.strip()):
            continue
        unit = m.group(3)
        # 期限类仅认（天/个月）时长锚：「日」多为落款/发布日期成分，
        # 「年」多为有效期/存续期（A15 0026/0050/0063 实测误拦形态）
        if unit in ("日", "年"):
            continue
        unit_class = ("字符" if unit in ("个字符", "字") else
                      "金额" if unit in ("元", "万元", "%") else
                      "期限" if unit in ("天", "个月") else "其他")
        q_has = {"字符": re.search(r"名称|字数|命名|简称", question),
                 "金额": re.search(r"费率|多少元|收费|缴纳|保障费|保费|"
                                   r"基准额", question),
                 "期限": _DEADLINE_Q.search(question),
                 "其他": None}[unit_class]
        # 期限类再收窄（110103）：仅当题面为带限定词的「X时限」（如「审批
        # 时限」）且锚句含同一限定词时才检查——泛「期限/多长时间」问法下
        # 证据中的各类时长锚（现场检查 3 个月、鉴定 4 个月等）与所问子维度
        # 无法确定对应，不判漏（A15 0050/0063 实测）
        if unit_class == "期限":
            mq = re.search(r"([一-龥]{2,4})时限", question)
            if not mq or mq.group(1)[:2] not in ev[max(
                    0, m.start() - 45):m.end() + 45]:
                continue
        near = ev[max(0, m.start() - 30):m.start()]
        qkw = set(re.findall(r"[一-龥]{2,4}", question))
        if q_has and (qkw & set(re.findall(r"[一-龥]{2,4}", near)) or True):
            v.append(_findings(
                "HARD_NUMBER_LEAK",
                f"证据硬锚「{anchor}」属题面所问{unit_class}维度但无要点"
                "承载（修 0041 漏 52 字符/0044 反向费率形态）"))
            break
    # ⑥ 主体过宽：要点以「X 等」并主体，而证据对应句无「等」
    for m in re.finditer(r"([一-龥]{2,12}(?:局|委|办|厅|部|中心))等", facts_txt):
        head = m.group(1)[-4:]
        for em in re.finditer(re.escape(head) + r"[^。；]{0,40}", ev):
            if "等" not in em.group(0):
                v.append(_findings(
                    "SUBJECT_SCOPE_OVERBROAD",
                    f"要点主体「{m.group(0)}」过宽：证据对应句为单责主体"
                    "（修 0036 形态）"))
                break
        break
    # ⑦ span 锚定：span 过短或命中标题/附件裸行
    for span in evidence_spans or []:
        s = span.strip()
        if 0 < len(s) <= 10 and not re.search(r"[，。；]", s):
            v.append(_findings(
                "SPAN_ANCHOR_SUSPECT",
                f"evidence_span 过短疑似标题锚「{s[:10]}」（修 0037 形态）"))
            break
    return v


def review_fact_evidence_binding(
    key_facts: list[str],
    chunk_texts: list[str],
    min_ratio: float = 0.4,
) -> list[dict]:
    """每条要点的数字/条款锚须能在证据 chunk 中定位。"""
    v: list[dict] = []
    joined = "\n".join(chunk_texts)
    for f in key_facts:
        nums = {x.replace(" ", "") for x in _NUM_UNIT.findall(f)}
        if not nums:
            continue
        joined_n = joined.replace(" ", "")
        miss = [x for x in nums if x not in joined_n]
        if miss and len(miss) / len(nums) >= 1.0:
            v.append(_findings(
                "FACT_EVIDENCE_UNBOUND",
                f"要点数值锚 {miss} 未在证据定位（修数值错配形态）"))
    return v
