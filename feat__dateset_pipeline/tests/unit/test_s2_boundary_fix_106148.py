# -*- coding: utf-8 -*-
"""106148 单测：引用列举截断（N10）与章标题混入（N12）段界修复。

回归矩阵（真实语料）：
  - N6 原反例（6459d1f）与 N10/N12 新反例：旧算法（106148 前谓词+无章
    标题段界）节选均被完整性校验拦住；
  - 修复后三题节选完整（句读收尾、列举/正文全保留、不吞章标题）；
  - 正例保护：N1-N9/N11 十题修复前后 prompt 指纹逐一不变（含已发送
    N1-N5/N7 与 105598 冻结一致的 N1/N3/N7/N11）；仅 N10/N12 变化。
合成用例：引用列举形态与 inline 章标题的最小复现。零模型调用。
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

import openkb_eval.datasets.builder.s2_generate.qad3_exec_gate as gate_mod  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3 import build_qad3_gen_prompt  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad3_exec_gate import (  # noqa: E402
    _article_span_for,
    _looks_like_reference,
    build_excerpt,
    segment_is_complete,
)
from openkb_eval.datasets.builder.s2_generate.d3_mining import _ART_NUM_RE  # noqa: E402

HOME = Path.home()
CP = HOME / "maifast/files/projects/PRJ-20261015104315/customer-private"
ROOT = HOME / "maifast/files/projects/PRJ-20261015104315"

if not CP.exists():
    pytest.skip("customer-private 语料不在位（受控数据，仅批执行环境可跑）",
                allow_module_level=True)

_SPECS: dict[str, dict] | None = None
_DOCS: dict[str, str] | None = None
_V3: dict[str, dict] | None = None


def _load():
    global _SPECS, _DOCS, _V3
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
        with zipfile.ZipFile(ROOT / "d3_exec_105598.zip") as zf:
            _V3 = {t["task_id"]: t for t in json.loads(
                zf.read("final_freeze_12_105598.json"))["tasks"]}
        _SPECS = {s["task_id"]: s for s in specs}
        _DOCS = docs
    return _SPECS, _DOCS, _V3


def _render_sha(spec: dict, docs: dict) -> tuple[str, dict]:
    exc = build_excerpt(spec, docs)
    prompt = build_qad3_gen_prompt(
        f"D3-105506-{spec['task_id']}", spec["doc_a_id"], exc["a"],
        spec["doc_b_id"], exc["b"])
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest(), exc


def _legacy_render_sha(spec: dict, docs: dict) -> tuple[str, dict]:
    """复刻 106148 之前行为：谓词无列举形态、无章标题段界。"""
    old_pred = gate_mod._looks_like_reference
    old_hdr = gate_mod._STRUCT_HEADING_RE

    def legacy_pred(doc, m):
        prev = doc[m.start() - 1] if m.start() > 0 else "\n"
        return prev == "》" or doc[m.end():m.end() + 3].startswith(("的规定", "规定"))
    gate_mod._looks_like_reference = legacy_pred
    gate_mod._STRUCT_HEADING_RE = re.compile(r"(?!x)x")   # 永不匹配
    try:
        return _render_sha(spec, docs)
    finally:
        gate_mod._looks_like_reference = old_pred
        gate_mod._STRUCT_HEADING_RE = old_hdr


def test_n10_enumeration_reference_fixed():
    """N10：旧算法在『第十五条、第十六条、…』列举处句中截断；修复后完整。"""
    specs, docs, _v3 = _load()
    s = specs["N10"]
    doc = docs[s["doc_b_id"]]
    anchor = s["hop2"]["evidence_span"]
    seg, _s, _e, art = _article_span_for(doc, anchor)
    assert art == "第五十三条"
    assert seg.rstrip().endswith("。")                      # 句读收尾
    for ref in ("第十五条", "第十六条", "第十七条", "第二十五条"):
        assert ref in seg                                  # 列举完整保留
    i = doc.find("违反本条例第十五条")
    m_ref = _ART_NUM_RE.search(doc, i + len("违反本条例"))
    assert m_ref is not None and m_ref.group() == "第十五条"
    assert _looks_like_reference(doc, m_ref) is True      # 列举项判定
    # 旧算法复刻：段尾停在列举中 → 完整性校验拦住
    _, legacy_exc = _legacy_render_sha(s, docs)
    legacy_b = legacy_exc["b"]
    assert any(p.rstrip() and p.rstrip()[-1] not in
               "。！？…’”』」）)\"" for p in legacy_b.split("\n\n"))


def test_n12_chapter_heading_fixed():
    """N12：旧算法吞入『## 第二章…』；修复后止于第五条句读。"""
    specs, docs, _v3 = _load()
    s = specs["N12"]
    doc = docs[s["doc_a_id"]]
    anchor = s["hop1"]["evidence_span"]
    seg, _s, _e, art = _article_span_for(doc, anchor)
    assert art == "第五条"
    assert seg.rstrip().endswith("储运的单位。")
    assert "第二章" not in seg and "安全生产条件和申请" not in seg
    _, legacy_exc = _legacy_render_sha(s, docs)
    assert "## 第二章安全生产条件和申请" in legacy_exc["a"]   # 旧算法吞标题


def test_n6_regression_still_held():
    """N6 原反例（6459d1f）在新谓词下依旧成立。"""
    specs, docs, _v3 = _load()
    exc = build_excerpt(specs["N6"], docs)
    assert exc["truncated"] is False
    assert "第七十五条" in exc["a"] and exc["a"].rstrip().endswith("给予处罚。")


def test_positive_fingerprints_untouched():
    """正例保护：N1-N9/N11 修复前后指纹逐一相同；仅 N10/N12 变化。"""
    specs, docs, v3 = _load()
    changed = []
    for tid, s in specs.items():
        new_sha, _ = _render_sha(s, docs)
        legacy_sha, _ = _legacy_render_sha(s, docs)
        if new_sha != legacy_sha:
            changed.append(tid)
        else:
            assert not _.get("truncated"), tid
    assert changed == ["N10", "N12"]
    for tid in ("N1", "N3", "N7", "N11"):        # 105598 冻结一致集
        new_sha, exc = _render_sha(specs[tid], docs)
        assert new_sha == v3[tid]["prompt_sha256"], tid
        assert exc["truncated"] is False, tid


def test_enumeration_form_synthetic():
    doc = "# 甲条例\n第二条 违反本条例第一条、第三条规定的，由主管部门处罚。\n第四条 占位。\n"
    seg, _s, _e, art = _article_span_for(doc, "违反本条例第一条、第三条规定的")
    assert art == "第二条"
    assert "第一条、第三条规定" in seg and seg.rstrip().endswith("。")
    doc2 = "# 乙办法\n第三条 正文完整。\n## 第二章许可与监管\n第四条 占位。\n"
    seg2, _s2, _e2, art2 = _article_span_for(doc2, "正文完整")
    assert art2 == "第三条" and "第二章" not in seg2
    assert segment_is_complete(seg2, "article") is True
