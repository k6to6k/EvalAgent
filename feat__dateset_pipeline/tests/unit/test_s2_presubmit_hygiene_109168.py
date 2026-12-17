# -*- coding: utf-8 -*-
"""109168：送审前文本卫生门回归（零模型调用）。

反例类型来自 S3 四包复核反馈（D3-0005/0006/0009/0010/0015 点名的缺陷
类型：整段重复/邻接重词/异常标点/括号重述/代码围栏/繁体残字/内部字段名
串入题面）；正例取自本仓已送审 D3 双包真实题面（QAD3-0020/0025，必须
零误报通过）。
"""
from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.presubmit_review import review_case

HOME = Path.home()
D3_PKGS = [
    HOME / "maifast/files/projects/PRJ-20261015104315/d3_s3_review_106148.zip",
    HOME / "maifast/files/projects/PRJ-20261015104315/d3_s3_incremental_106377.zip",
]

_SPAN = {"span": "药品监督管理部门按照职责分工对该行为实施处罚。"}
_FACTS = ["药品监督管理部门按照职责分工对该行为实施处罚。"]


def _review(question: str, paraphrases=None):
    return review_case(case_id="T-HYG", question=question,
                       paraphrases=paraphrases or [], facts=_FACTS,
                       gold_spans=[_SPAN])


# ---------------------------------------------------------------- 反例（S3 类型）

@pytest.mark.parametrize("question,code", [
    # D3-0006：邻接重词 + 异常标点「？。」
    ("集群的地址池地址池耗尽时应如何处理？。", "QUESTION_ADJACENT_WORD_DUP"),
    ("该情形应如何处理？。", "QUESTION_ABNORMAL_PUNCT"),
    # D3-0005：shortLabel 重复「攻击（攻击）」+ 字段名串入
    ("标签取值应为攻击（攻击）。", "QUESTION_PAREN_REDUNDANT"),
    ("输出 shortLabel 为何值？", "QUESTION_FIELD_LABEL_LEAK"),
    # D3-0009：workList 整段重复（≥20 字连续段出现 2 次）
    ("某系统维护 workList：运维人员应在变更窗口内完成节点池配额核对与"
     "弹性策略校验，运维人员应在变更窗口内完成节点池配额核对与弹性策略"
     "校验，并留存审批记录。应如何操作？",
     "QUESTION_REPEAT_SEGMENT"),
    # D3-0010：Kubernetes 繁体/同形残字
    ("部署 Kuberneteѕ 集群时应注意什么？", "QUESTION_TRADITIONAL_RESIDUE"),
    ("部署 Kubernetes 之外的 Kubernete 组件时应注意什么？",
     "QUESTION_TRADITIONAL_RESIDUE"),
    # D3-0015：代码围栏
    ("配置如下：\n```json\n{\"a\": 1}\n```\n是否有效？", "QUESTION_CODE_FENCE"),
])
def test_hygiene_counterexamples_block(question, code):
    r = _review(question)
    codes = [f.code for f in r.findings]
    assert code in codes, f"未拦截 {code}；实际 findings={codes}"
    assert r.disposition in ("BLOCK", "S2_REVIEW")


def test_hygiene_abnormal_punct_blocks():
    r = _review("答案是什么？？")
    assert any(f.code == "QUESTION_ABNORMAL_PUNCT" for f in r.findings)


# ---------------------------------------------------------------- 正例（零误报）

def test_hygiene_clean_question_passes():
    r = _review("某商贩未经批准擅自在城乡集市贸易市场设点销售药品，"
                "且所售药品超出批准经营范围，按照现行药品监管法律规定，"
                "他将面临怎样的处罚后果？")
    assert not [f for f in r.findings if f.code.startswith("QUESTION_")]


def test_hygiene_real_d3_questions_pass():
    """已送审 D3 双包真实题面过卫生门零误报（抽样两条 + 全量扫描）。"""
    if not all(p.exists() for p in D3_PKGS):
        pytest.skip("D3 送审双包不在本机")
    checked = 0
    for zp in D3_PKGS:
        with zipfile.ZipFile(zp) as zf:
            for n in zf.namelist():
                if not n.startswith("cases/") or not n.endswith(".json"):
                    continue
                d = json_loads(zf.read(n))
                q = (d.get("case") or {}).get("question") or ""
                if not q:
                    continue
                r = _review(q)
                hyg = [f for f in r.findings if f.code.startswith("QUESTION_")]
                assert not hyg, f"{n} 误报：{[f.code for f in hyg]}"
                checked += 1
    assert checked >= 10


def json_loads(b: bytes):
    import json
    return json.loads(b.decode("utf-8"))


def test_hygiene_paraphrase_layer_covered():
    r = _review("该情形如何处理？", paraphrases=["地址池地址池耗尽怎么办？"])
    assert any(f.code == "QUESTION_ADJACENT_WORD_DUP" for f in r.findings)
