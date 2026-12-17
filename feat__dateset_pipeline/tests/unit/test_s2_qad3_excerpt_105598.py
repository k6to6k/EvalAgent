# -*- coding: utf-8 -*-
"""105598 单测：条款级可回锚节选构造（99433/99813 同型输入策略）。

覆盖：逐字回锚切片、证据完整保留、anchor 自身条号开头、条款内引用条号
不误截（end 越过 anchor 末尾）、链 B 文档解析（REF 反向型：规格 doc_b=
链 A）、无条款结构回退窗口、超长条款 truncated 标记。零模型调用。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    EXCERPT_ARTICLE_CAP,
    _article_span_for,
    _chain_b_doc,
    build_excerpt,
)

DOC_A = ("# 甲实施条例\n"
         "第三十九条 商标、字号或者寄递详情单所属经营快递业务的企业违反"
         "本办法第三十八条规定的，由邮政管理部门依照《中华人民共和国快递"
         "暂行条例》第四十一条的规定予以处罚。\n"
         "第四十条 无关条款，只是占位，不应进入节选。\n")
DOC_B = ("# 乙法\n"
         "第四十一条 两个以上经营快递业务的企业使用统一的商标、字号或者"
         "寄递详情单经营快递业务，应当签订书面协议。\n"
         "第四十二条 无关占位条款。\n")
DOCS = {"doc-a": DOC_A, "doc-b": DOC_B}


def spec_ref_reverse() -> dict:
    """REF 反向型（N1-N9/N11 同型）：doc_a=hop1 引用方（链 B），doc_b=链 A。"""
    return {
        "task_id": "T1", "chain_id": "REF|doc-b|doc-a|第四十一条",
        "doc_a_id": "doc-a", "doc_b_id": "doc-b",
        "hop1": {"evidence_span": "商标、字号或者寄递详情单所属经营快递业务的企业违反"
                                  "本办法第三十八条规定的"},
        "hop2": {"evidence_span": "第四十一条 两个以上经营快递业务的企业使用统一的"},
        "chain": {"bridge_source": "explicit_reference",
                  "b_consume": "由邮政管理部门依照《中华人民共和国快递"
                               "暂行条例》第四十一条的规定予以处罚。"},
    }


def test_excerpt_verbatim_and_evidence_covered():
    exc = build_excerpt(spec_ref_reverse(), DOCS)
    # 逐字回锚：每段是原 doc 连续子串
    for part in exc["a"].split("\n\n"):
        assert part in DOC_A
    for part in exc["b"].split("\n\n"):
        assert part in DOC_B
    # 权威证据完整保留；无关条款不混入
    assert "第三十八条" in exc["a"] and "第四十一条" in exc["a"]
    assert exc["b"].startswith("第四十一条") and "第四十二条" not in exc["b"]


def test_chain_b_doc_resolution_reverse_type():
    spec = spec_ref_reverse()
    # 链 B=doc-a（引用方）——bridge 句归 doc-a，不猜 doc_b
    assert _chain_b_doc(spec, DOCS) == "doc-a"
    exc = build_excerpt(spec, DOCS)
    assert "予以处罚" in exc["a"]


def test_anchor_starting_with_article_number():
    seg, s, e, art = _article_span_for(
        DOC_B, "第四十一条 两个以上经营快递业务的企业使用统一的")
    assert art == "第四十一条" and seg.startswith("第四十一条")


def test_intra_article_reference_not_truncating():
    # 39 条正文引用 38 条与 41 条——条款尾须越过 anchor 末尾，证据完整入段
    seg, _s, _e, art = _article_span_for(DOC_A, "第四十一条的规定予以处罚。")
    assert art == "第三十九条"
    assert "第四十一条的规定予以处罚。" in seg  # anchor 完整入段
    assert seg.rstrip().endswith("予以处罚。")   # 尾=下一条号前


def test_window_fallback_without_article_number():
    doc = "# 丙规定\n尾矿库，是指筑坝拦截谷口或者围地构成的场所。\n"
    seg, s, _e, art = _article_span_for(doc, "尾矿库，是指筑坝拦截")
    assert art == "" and seg in doc and s >= 0


def test_truncated_flag_on_overlong_article():
    spec = {
        "task_id": "T2", "chain_id": "REF|doc-b|doc-a|第九十九条",
        "doc_a_id": "doc-a", "doc_b_id": "doc-b",
        "hop1": {"evidence_span": "商标、字号"},
        "hop2": {"evidence_span": "第四十一条 两个以上"},
        "chain": {"b_consume": ""},
    }
    long_docs = {"doc-a": "第一条 商标、字号" + "超长条款正文。" * 400 + "\n第二条 占位。\n",
                 "doc-b": DOC_B}
    exc = build_excerpt(spec, long_docs)   # hop1 证据完整保留（段不截断锚）
    assert exc["truncated"] is True        # 单段超上限即标记→该题改走全文
    assert EXCERPT_ARTICLE_CAP == 1_500
