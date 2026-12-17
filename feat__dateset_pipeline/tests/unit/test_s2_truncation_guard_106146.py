# -*- coding: utf-8 -*-
"""106146 单测：条款截取修复（6459d1f）接入冻结与恢复入口——节选完整性校验。

回归锚点（N6 真实条款，药品管理法实施条例第六十六条）：
  - 旧算法节选（条款尾停在『依照《药品管理法》』引用形态处）被完整性
    校验拦住（segment_is_complete=False → 冻结前停止）；
  - 修复后节选保留条款内引用（第七十五条）及其后正文，句读收尾，完整性通过；
  - 已接受正例（N1/N3/N7——105598 冻结指纹未变）正常通过；
  - 冻结门额外拦住两处未发送题的潜在缺陷：N10（引用列举句中截断——
    『本条例第十五条、第十六条、第十七条、』形态，_looks_like_reference
    不覆盖，完整性校验兜底）与 N12（条款完整但段界吞入章标题）。
零模型调用；customer-private 语料不在位时整模块跳过。
"""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from openkb_eval.datasets.builder.s2_generate.d3_mining import _ART_NUM_RE  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    _article_span_for,
    _looks_like_reference,
    build_excerpt,
    segment_is_complete,
)

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"

if not CP.exists():
    pytest.skip("customer-private 语料不在位（受控数据，仅批执行环境可跑）",
                allow_module_level=True)

_SPECS: dict[str, dict] | None = None
_DOCS: dict[str, str] | None = None


def _load():
    global _SPECS, _DOCS
    if _SPECS is None:
        specs: list[dict] = []
        for z, key, sub in (
                ("d3_rescan_105341_specs.zip", "d3_rescan_105341_specs.json", "frozen_tasks"),
                ("d3_105439_specs8.zip", "d3_105439_specs8.json", "tasks"),
                ("d3_batch_105446_specs.zip", "new_specs_105446.json", "tasks")):
            with zipfile.ZipFile(ROOT / z) as zf:
                specs.extend(json.loads(zf.read(key))[sub])
        docs: dict[str, str] = {}
        for cf in sorted(CP.glob("gen_run/v2_input_97777/*/corpus.jsonl")) + sorted(
                CP.glob("gen_run/batch_input_96257/*/corpus.jsonl")):
            for line in cf.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    docs.setdefault(r["doc_id"], "")
                    docs[r["doc_id"]] += r.get("text") or ""
        _SPECS = {s["task_id"]: s for s in specs}
        _DOCS = docs
    return _SPECS, _DOCS


def test_n6_old_algorithm_excerpt_blocked_by_integrity_check():
    """旧算法条款尾（未跳过引用形态）→ 句中截断 → 完整性校验拦住。"""
    specs, docs = _load()
    n6 = specs["N6"]
    doc = docs[n6["doc_a_id"]]
    anchor = n6["hop1"]["evidence_span"]
    seg_new, s, e, art = _article_span_for(doc, anchor)
    assert art == "第六十六条"
    anchor_end = doc.find(anchor) + len(anchor)
    # 复刻 6459d1f 之前的旧算法：条款尾不跳过引用形态
    nxt_old = _ART_NUM_RE.search(doc, max(s + len(art) + 30, anchor_end))
    assert nxt_old is not None and nxt_old.group() == "第七十五条"
    assert _looks_like_reference(doc, nxt_old) is True  # 旧停点确为引用形态
    old_seg = doc[s:nxt_old.start()]
    assert old_seg.rstrip().endswith("《药品管理法》")  # N6 模型拒绝所指截断处
    assert segment_is_complete(old_seg, "article") is False  # 冻结前拦住


def test_n6_new_excerpt_keeps_reference_and_following_text():
    """修复后：条款内引用+其后正文保留，句读收尾，完整性通过。"""
    specs, docs = _load()
    n6 = specs["N6"]
    exc = build_excerpt(n6, docs)
    assert exc["truncated"] is False and exc["truncation_details"] == []
    a = exc["a"]
    assert "第七十五条" in a                       # 条款内引用保留
    i = a.find("第七十五条")
    j = a.find("。", i)
    assert j > i and "给予处罚" in a[i:j]          # 引用后仍有正文并句读收尾
    assert a.rstrip().endswith("给予处罚。")
    for part in a.split("\n\n"):                   # 逐字回锚不变
        assert part in docs[n6["doc_a_id"]]
    assert n6["hop2"]["evidence_span"] in exc["b"]
    # 段界不越入下一条款：span 终点即第六十七条头
    doc = docs[n6["doc_a_id"]]
    _seg, _s, e2, _art = _article_span_for(doc, n6["hop1"]["evidence_span"])
    assert doc[e2:e2 + 5] == "第六十七条"


def test_positive_accepted_cases_still_pass():
    """正例（N1/N3/N7：105598 冻结指纹未变）节选完整性照常通过。"""
    specs, docs = _load()
    for tid in ("N1", "N3", "N7"):
        s = specs[tid]
        exc = build_excerpt(s, docs)
        assert exc["truncated"] is False, tid
        assert exc["truncation_details"] == [], tid
        assert s["hop1"]["evidence_span"] in exc["a"], tid
        assert s["hop2"]["evidence_span"] in exc["b"], tid


def test_freeze_gate_catches_latent_cuts_n10_n12():
    """冻结门曾拦出的两处未发送缺陷已在 106148 修复——本用例改为钉住修复后状态。

    106146 时点：N10（引用列举句中截断）/N12（段界吞入『## 第二章…』章
    标题）均被完整性校验拦住留档；106148 修复段界后两题节选完整通过。
    旧算法反例回归见 test_s2_boundary_fix_106148.py。"""
    specs, docs = _load()
    n10 = build_excerpt(specs["N10"], docs)
    assert n10["truncated"] is False and n10["truncation_details"] == []
    assert all(seg.rstrip().endswith("。") for seg in [n10["a"].split("\n\n")[-1],
                                                       n10["b"].split("\n\n")[-1]])
    n12 = build_excerpt(specs["N12"], docs)
    assert n12["truncated"] is False and n12["truncation_details"] == []
    assert "## 第二章" not in n12["a"]


def test_sentence_cut_flags_truncation_details():
    """合成用例：条款段无句读收尾 → truncated + sentence_cut 详情。"""
    doc_x = ("# 甲办法\n"
             "第二条 本条正文没有句读收尾，随后仍是同一句的延续成分未收尾，"
             "且条款始终没有句读出现\n"
             "第三条 占位。\n")
    doc_y = "# 乙法\n第五条 正例条款，句读完整。\n第六条 占位。\n"
    spec = {"task_id": "TX", "chain_id": "REF|doc-y|doc-x|第二条",
            "doc_a_id": "doc-x", "doc_b_id": "doc-y",
            "hop1": {"evidence_span": "本条正文没有句读收尾"},
            "hop2": {"evidence_span": "第五条 正例条款"},
            "chain": {"b_consume": ""}}
    exc = build_excerpt(spec, {"doc-x": doc_x, "doc-y": doc_y})
    assert exc["truncated"] is True
    assert len(exc["truncation_details"]) == 1
    d = exc["truncation_details"][0]
    assert d["doc_id"] == "doc-x" and d["article"] == "第二条"
    assert d["kind"] == "article" and d["reason"] == "sentence_cut"
    assert d["tail_context"].endswith("条款始终没有句读出现")
    assert "第五条" in exc["b"] and "第五条 正例条款，句读完整。" in exc["b"]  # 正例侧不受影响


def test_segment_is_complete_window_kind_passthrough():
    """window 回退段非条款级策略，不参与完整性校验（历史口径保留）。"""
    assert segment_is_complete("任意窗口文本，无句读", "window") is True
    assert segment_is_complete("完整条款。", "article") is True
    assert segment_is_complete("句中截断于《药", "article") is False
    assert segment_is_complete("", "article") is False
