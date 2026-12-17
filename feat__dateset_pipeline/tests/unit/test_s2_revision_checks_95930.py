"""95930-②：五类问题离线回归检查器 + r2 修订候选全过回归。

分层（不冒充语义验收）：
- 程序可确定：题外 facts 检测（要点不在题面关键词族内→提示）、重复 facts
  （精确/归一化重复）、证据未覆盖全部要点（每要点有锚定 span）、适用条件
  缺失（含数值额度/赔付断言但无限定词——提示层）、主体歧义（含『不能/
  可以』断言但无主体名词——提示层）。
- 语义待审：题面独立可理解性、要点充分性、近似重复判定——显式交 S3。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


_TOPIC_TOKENS = re.compile(r"[一-鿿A-Za-z0-9·]+")


def _tokens(text: str) -> set[str]:
    """中文无空格分词不可靠——用词 token ∪ 字符 bigram 作为锚定/交叠口径
    （程序提示层检查用，非语义判定）。"""
    words = set(_TOPIC_TOKENS.findall(text))
    bigrams = {text[i : i + 2] for i in range(len(text) - 1) if text[i : i + 2].strip()}
    return words | bigrams


def off_topic_facts(question: str, facts: list[str]) -> list[dict[str, str]]:
    """程序可确定（提示层）：要点与题面零主题词交叠 → 题外提示。"""
    q = _tokens(question)
    out = []
    for f in facts:
        overlap = q & _tokens(f)
        if not overlap:
            out.append(
                {
                    "fact": f[:50],
                    "check": "off_topic_hint",
                    "note": "与题面零词交叠——题外候选，人工确认",
                }
            )
    return out


def duplicate_facts(facts: list[str]) -> list[dict[str, str]]:
    """程序可确定：归一化重复（精确）。"""
    seen: dict[str, str] = {}
    out = []
    for f in facts:
        key = re.sub(r"\s+", "", f).casefold()
        if key in seen:
            out.append({"fact": f[:50], "check": "duplicate_exact", "duplicate_of": seen[key][:50]})
        else:
            seen[key] = f
    return out


def evidence_covers_all(facts: list[str], spans: list[str]) -> list[dict[str, str]]:
    """程序可确定（锚定近似）：每个要点须至少被一个证据 span 部分支撑
    （要点数值/关键 token 出现在某 span——非语义蕴含，仅锚定检查）。"""
    out = []
    span_tokens = _tokens("".join(spans))
    for f in facts:
        ft = _tokens(f)
        support = ft & span_tokens
        if not support:
            out.append(
                {
                    "fact": f[:50],
                    "check": "no_evidence_anchor",
                    "note": "要点无证据锚定 token——需人工核实来源",
                }
            )
    return out


_CONDITION_WORDS = ("告知", "核保", "等待期", "免赔额", "限", "以《", "审核", "前提", "条件")
_ASSERT_NUM = re.compile(r"\d[\d,，.]*\s*(元|万|%|天|日|岁|次)")


def missing_applicability(facts: list[str]) -> list[dict[str, str]]:
    """提示层：含数值/赔付断言但全套 facts 无任何限定词 → 适用条件缺失提示。"""
    joined = "".join(facts)
    has_assert = bool(_ASSERT_NUM.search(joined))
    has_condition = any(w in joined for w in _CONDITION_WORDS)
    if has_assert and not has_condition:
        return [
            {
                "check": "applicability_missing_hint",
                "note": "facts 含数值/赔付断言但无告知/核保/等待期/限额等限定词——适用条件可能缺失，人工确认",
            }
        ]
    return []


_SUBJECTLESS = re.compile(
    r"(?<!同一被保险人)(?<!投保人)(?<!被保险人)(不能|可以|须|需)(同时|继续|单独)?"
)


def subject_ambiguity(question: str, facts: list[str]) -> list[dict[str, str]]:
    """提示层：断言式要点无主体名词 → 主体歧义提示。"""
    out = []
    subjects = ("被保险人", "投保人", "产品", "保险人", "医疗机构", "医院")
    for f in facts:
        if _SUBJECTLESS.search(f) and not any(s in f for s in subjects):
            out.append(
                {
                    "fact": f[:50],
                    "check": "subject_ambiguous_hint",
                    "note": "断言无明确主体——人工确认",
                }
            )
    return out


def run_five_checks(question: str, facts: list[str], spans: list[str]) -> dict[str, list]:
    return {
        "off_topic": off_topic_facts(question, facts),
        "duplicates": duplicate_facts(facts),
        "evidence_coverage": evidence_covers_all(facts, spans),
        "applicability": missing_applicability(facts),
        "subject": subject_ambiguity(question, facts),
    }


def test_r2_candidates_pass_regression() -> None:
    """r2 修订候选（95930 r1 意见修订后）应通过五类程序检查。"""
    rev_path = Path(
        "/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private/revision_r2_95930/revision_candidates_r2.json"
    )
    if not rev_path.exists():
        import pytest

        pytest.skip("r2 修订候选不在本环境")
    revs = json.loads(rev_path.read_text(encoding="utf-8"))
    assert len(revs) == 5
    PRIV = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
    RUNS = {
        "QAD1-0001": "run-20261118T093902Z-f9261f36",
        "QAD1-0002": "run-20261118T103743Z-eu-ctr",
        "QAD1-0003": "run-20261118T103743Z-eu-ctr",
        "QAD1-0004": "run-20261119T-C1R-C0002",
        "QAD1-0005": "run-20261119T-C1R-C0003",
    }
    for r in revs:
        rd = PRIV / "gen_run" / RUNS[r["unit_id"]]
        row = next(
            json.loads(x)
            for x in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
            if json.loads(x)["case"]["case_id"] == r["unit_id"]
        )
        r["question"] = row["case"]["question"]
    # r1 0002 的重复为**同义不同字**（语义级）——程序精确检查不命中属正确分层
    # （语义重复归 S3/人工，程序不冒充）；用真正精确重复样例验证检查器有效性
    # 见 test_r1_known_issues_detected。此处断言 r1 facts 精确检查无误报。
    r1_0002_facts = revs[1]["lineage"]["r1_facts"]
    r1_report = run_five_checks(
        "BNCT限定的日本指定医院有哪些？", r1_0002_facts, revs[1]["new_gold_spans"]
    )
    assert r1_report["duplicates"] == [], "同义不同字不应被精确检查误报（语义级归 S3）"
    # r2 全过
    for r in revs:
        q = r.get("question") or ""
        rep = run_five_checks(q, r["new_facts"], r["new_gold_spans"])
        hard = rep["duplicates"] + rep["evidence_coverage"]
        assert not hard, (r["unit_id"], hard)
        soft = rep["off_topic"] + rep["applicability"] + rep["subject"]
        # 提示层允许为空或已登记待审（r2 已按意见处理）——程序不宣称语义解决
        if soft:
            print(f"{r['unit_id']} 提示层待审项:", soft)


def test_r1_known_issues_detected() -> None:
    """r1 五类问题回放：检查器能检出（回归有效性）。
    分层说明：r1 0002 的同义重复（表述不同）为语义级问题——程序精确检查
    不命中属正确行为（人工/S3 判定），检查器有效性用真精确重复样例验证。"""
    # 精确重复（检查器有效性——归一化后一致）
    rep0 = duplicate_facts(["医院为大阪关西BNCT中心", "医院为大阪 关西BNCT中心"])
    assert rep0, "归一化精确重复应检出"
    # 题外（0001 床位费）
    rep = run_five_checks(
        "涵盖哪三种先进疗法？",
        [
            "质子重离子治疗，限中国大陆（床位费限1,500元/天）",
            "涵盖质子重离子（中国大陆）、硼中子俘获治疗（日本指定医院）、光免疫疗法（日本指定医院）",
        ],
        ["涵盖质子重离子（中国大陆）、硼中子俘获治疗（日本指定医院）、光免疫疗法（日本指定医院）"],
    )
    assert rep["off_topic"], "床位费题外要点应被提示"
    # 适用条件缺失（额度断言无限定）
    rep2 = missing_applicability(["既往症额度首年5,000元", "第四年起全额理赔"])
    assert rep2, "无告知/核保限定的额度断言应提示"
    # 主体歧义
    rep3 = subject_ambiguity("可以同时投保吗", ["不能同时持有"])
    assert rep3, "无主体断言应提示"
