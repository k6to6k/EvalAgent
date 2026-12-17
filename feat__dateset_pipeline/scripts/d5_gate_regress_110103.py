# -*- coding: utf-8 -*-
"""110103：bc8fab5 语义门三组回归 + B9 逐项核实（零模型调用）。

- A15（双方通过）：门必须零命中——任何命中=误拦；
- 19 NEEDS_FIX：r1/r2 各跑一次，看各规则抓到什么（C11 曾通过 NLI，D8 双挂）；
- B9（语义过/NLI 未过）：门跑 r1 + 逐要点数值/字面锚对快照核实，分类
  「判定缺陷 vs 要点措辞」，不按分数改题。
"""
from __future__ import annotations

import csv
import json
import re
import sys
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad5_review_gates import (  # noqa: E402
    review_semantic_gates)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FB = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
          "/.mai_runtime/scratch/d5fb2")
R2 = json.loads((C / "customer-private/revision_d5_r2_110103"
                 "/candidates_d5_r2_110103.json").read_text(encoding="utf-8"))["cases"]

# 桶划分：S3_D5_103999补发与回归集_20261209.zip::D5_103999_回归集划分.csv
buckets = {
    "A_双方通过": ["QAD5-0025", "QAD5-0026", "QAD5-0029", "QAD5-0031",
                 "QAD5-0032", "QAD5-0033", "QAD5-0040", "QAD5-0046",
                 "QAD5-0048", "QAD5-0050", "QAD5-0058", "QAD5-0060",
                 "QAD5-0061", "QAD5-0063", "QAD5-0066"],
    "B_语义通过但NLI不过": ["QAD5-0024", "QAD5-0034", "QAD5-0035",
                        "QAD5-0038", "QAD5-0042", "QAD5-0045", "QAD5-0047",
                        "QAD5-0052", "QAD5-0053"],
    "C_NLI通过但语义需改": ["QAD5-0028", "QAD5-0036", "QAD5-0037",
                        "QAD5-0039", "QAD5-0041", "QAD5-0043", "QAD5-0044",
                        "QAD5-0049", "QAD5-0055", "QAD5-0056", "QAD5-0065"],
    "D_双方均未通过": ["QAD5-0027", "QAD5-0030", "QAD5-0051", "QAD5-0054",
                   "QAD5-0057", "QAD5-0059", "QAD5-0062", "QAD5-0064"],
}
A15, B9 = buckets["A_双方通过"], buckets["B_语义通过但NLI不过"]
CD = buckets["C_NLI通过但语义需改"] + buckets["D_双方均未通过"]

cases = {}
with zipfile.ZipFile(C / "d5_103999_s3_submission.zip") as zf:
    names = zf.namelist()
    for n in names:
        if n.endswith("candidates.jsonl"):
            for l in zf.read(n).decode("utf-8").splitlines():
                if l.strip():
                    r = json.loads(l)
                    cases[r["case"]["case_id"]] = {
                        "case": r["case"],
                        "snap": zf.read(
                            f"context_snapshots/{r['case']['case_id']}"
                            ".snapshot.txt").decode("utf-8")}


def run(cid, facts):
    c = cases[cid]["case"]
    return [f["code"] for f in review_semantic_gates(
        question=c["question"], key_facts=facts,
        evidence_text=cases[cid]["snap"])]


print("== A15 双通过（必须零命中）")
a_hits = {}
for cid in A15:
    h = run(cid, cases[cid]["case"]["key_facts"])
    if h:
        a_hits[cid] = h
        print(f"  误拦 {cid}: {h}")
print(f"  命中 {len(a_hits)}/{len(A15)}")

print("\n== 19 NEEDS_FIX（r1 → r2 门变化）")
for cid in sorted(CD):
    h1 = run(cid, cases[cid]["case"]["key_facts"])
    h2 = run(cid, R2[cid]["key_facts"]) if cid in R2 else None
    tag = "清除" if h1 and not h2 else ("残留" if h2 else ("未中" if not h1 else "?"))
    print(f"  {cid}: r1 {h1} → r2 {h2} [{tag}]")

print("\n== B9 语义过/NLI未过：门命中 + 逐要点锚核实")
_NUM = re.compile(r"\d+(?:\.\d+)?(?:个字符|字|天|日|日內|日内|个月|年|次|倍|%|元|万元|人|家|项)")
b_report = {}
for cid in sorted(B9):
    h = run(cid, cases[cid]["case"]["key_facts"])
    snap_n = re.sub(r"[\s　]+", "", cases[cid]["snap"])
    bad, ok = [], []
    for f in cases[cid]["case"]["key_facts"]:
        nums = set(_NUM.findall(f))
        fn = re.sub(r"[\s　]+", "", f)
        miss = [x for x in nums if x not in snap_n]
        if miss:
            bad.append({"fact": f[:60], "miss_anchors": miss})
        else:
            ok.append(f[:40])
    b_report[cid] = {"gates": h, "facts_bad_anchor": bad, "facts_ok": len(ok)}
    print(f"  {cid}: gates={h} | 数值锚未定位 {len(bad)} 条")
    for b in bad:
        print(f"      miss {b['miss_anchors']} @ {b['fact']}")

out = {"a15_false_block": a_hits,
       "fix19_r1_r2": {cid: {"r1": run(cid, cases[cid]["case"]["key_facts"]),
                             "r2": run(cid, R2[cid]["key_facts"]) if cid in R2 else None}
                       for cid in CD},
       "b9_detail": b_report,
       "code_dist_r1_19": dict(Counter(x for cid in CD
                                       for x in run(cid, cases[cid]["case"]["key_facts"])))}
(C / "customer-private/revision_d5_r2_110103"
 "/gate_regression_110103.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8",
    newline="\n")
print("\n输出: gate_regression_110103.json")
