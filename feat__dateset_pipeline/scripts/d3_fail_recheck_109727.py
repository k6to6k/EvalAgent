# -*- coding: utf-8 -*-
"""109727：109631 D3 补产批 6 道失败离线复验（零模型调用）。

口径（与原门一致，不做放宽）：
- 证据门：hop.evidence_span 逐字 ∈ 冻结实发快照（hop1_excerpt/hop2_excerpt）；
  另记归一化（去空白）与全文语料两个对照口径，仅用于定性"差多少"，
  不作为回收依据。
- 结构门：validate_multihop 复跑（原始响应重解析后构造 MultiHopCase）。
- 回收判定：原始响应经重解析后证据与结构全部过原门 → 计入回收；
  任一门不过 → 维持失败（不重发，零模型调用）。
"""
from __future__ import annotations

import difflib
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad3 import (  # noqa: E402
    MultiHopCase, Hop, parse_generation_payload, validate_multihop)
import importlib.util as iu  # noqa: E402

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
RUN = C / "customer-private/gen_run/batch_exec_d3_fill_109631"
FREEZE = C / "d3_fill_freeze_109616.zip"
FAILED = ["QAD3-0249", "QAD3-0250", "QAD3-0251", "QAD3-0252", "QAD3-0257",
          "QAD3-0259"]


def norm(t: str) -> str:
    return re.sub(r"[\s　]+", "", t)


def main() -> int:
    spec = iu.spec_from_file_location("d3_specs_109168",
                                      REPO / "scripts/d3_specs_109168.py")
    m = iu.module_from_spec(spec)
    sys.modules.setdefault("d3_specs_109168", m)
    spec.loader.exec_module(m)
    docs = m.load_corpus()
    with zipfile.ZipFile(FREEZE) as zf:
        tasks = {t["chain_id"]: t for t in json.loads(
            zf.read("d3_fill_freeze_109616_manifest.json"))["tasks"]}
    calls = {c["case_id"]: c for c in (
        json.loads(l) for l in
        (RUN / "provider_calls.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip())}
    report = []
    for cid in FAILED:
        c = calls[cid]
        t = tasks[c["task_id"]]
        excerpt_a, excerpt_b = t["hop1_excerpt"], t["hop2_excerpt"]
        obj, classification, _ = parse_generation_payload(c["raw_response"])
        entry = {"case_id": cid, "task_id": c["task_id"],
                 "classification": classification, "verdict": "keep_failed",
                 "notes": []}
        if obj is None or obj.get("status") != "generated":
            entry["notes"].append(f"重解析仍不可用：{classification}")
            report.append(entry)
            continue
        hops_raw = obj.get("hops") or []
        if len(hops_raw) != 2:
            entry["notes"].append(f"hops={len(hops_raw)}")
            report.append(entry)
            continue
        texts = {t["doc_a_id"]: excerpt_a, t["doc_b_id"]: excerpt_b}
        spans_ok, hopinfo = True, []
        for i, h in enumerate(hops_raw, 1):
            key = str(h.get("doc", ""))
            doc_id = (t["doc_a_id"] if key == "A"
                      else t["doc_b_id"] if key == "B" else None)
            span = str(h.get("evidence_span", ""))
            verbatim = doc_id is not None and span in texts.get(doc_id, "")
            norm_ok = doc_id is not None and norm(span) in norm(
                texts.get(doc_id, ""))
            in_full_doc = doc_id is not None and span in docs.get(doc_id, "")
            ratio = (difflib.SequenceMatcher(
                None, norm(span)[:120],
                norm(texts.get(doc_id, ""))).find_longest_match(0, min(
                    len(norm(span)), 120), 0, len(norm(texts.get(doc_id, ""))
                )).size if span else 0)
            if not verbatim:
                spans_ok = False
            hopinfo.append({
                "hop": i, "doc": key,
                "span_head": span[:72],
                "verbatim_in_snapshot": verbatim,
                "normalized_in_snapshot": norm_ok,
                "verbatim_in_full_doc": in_full_doc,
                "longest_common_run": ratio,
            })
        entry["hops"] = hopinfo
        if not spans_ok:
            for hi in hopinfo:
                if not hi["verbatim_in_snapshot"]:
                    entry["notes"].append(
                        f"hop{hi['hop']} 证据未逐字命中快照（归一化命中="
                        f"{hi['normalized_in_snapshot']}，全文命中="
                        f"{hi['verbatim_in_full_doc']}，最长公共串="
                        f"{hi['longest_common_run']}）")
        # 结构门复跑（证据门通过才有意义，但仍全跑留痕）
        try:
            hops = [Hop(step=i, hop_doc_id=(
                t["doc_a_id"] if str(h.get("doc")) == "A" else t["doc_b_id"]),
                sub_question=str(h.get("sub_question", "")),
                evidence_span=str(h.get("evidence_span", "")),
                step_result=str(h.get("step_result", "")))
                for i, h in enumerate(hops_raw, 1)]
            gold = []
            for h in hops:
                if h.hop_doc_id not in gold:
                    gold.append(h.hop_doc_id)
            case = MultiHopCase(
                case_id=cid, question=str(obj.get("question", "")), hops=hops,
                final_answer=str(obj.get("final_answer", "")),
                gold_doc_ids=gold,
                gold_spans=[{"doc_id": h.hop_doc_id, "span": h.evidence_span}
                            for h in hops], evaluation_k=10,
                metadata={"bridge_explanation":
                          str(obj.get("bridge_explanation", ""))})
            issues = validate_multihop(case, texts)
            entry["structural_issues"] = issues
            if spans_ok and not issues:
                entry["verdict"] = "recovered"
        except Exception as exc:
            entry["notes"].append(f"结构复跑异常：{exc}")
        report.append(entry)
    for e in report:
        print(f"== {e['case_id']} {e['task_id']} → {e['verdict']}")
        for h in e.get("hops", []):
            print(f"   hop{h['hop']} [{h['doc']}] verbatim={h['verbatim_in_snapshot']}"
                  f" norm={h['normalized_in_snapshot']} full={h['verbatim_in_full_doc']}"
                  f" lcr={h['longest_common_run']} | {h['span_head']}")
        for n in e.get("notes", []):
            print("   ·", n)
        for s in e.get("structural_issues", []):
            print("   结构:", s[:160])
    out = Path.home() / (
        "maifast/files/projects/PRJ-20261015104315/customer-private/"
        "D3补产失败复验_109727.json")
    out.write_text(json.dumps({
        "schema_version": "d3-fill-fail-recheck/1", "demand": 109727,
        "model_calls": 0, "basis": "109631 原始响应×冻结实发快照，原门口径复跑",
        "results": report}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    rec = sum(1 for e in report if e["verdict"] == "recovered")
    print(f"\n复验结论：回收 {rec}/6｜报告 {out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
