# -*- coding: utf-8 -*-
"""110089：D5 语义门 285 题回归（反例=已确认 7 例；正例=NLI 通过 203 题）。"""
from __future__ import annotations

import csv
import io
import json
import sys
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad5_review_gates import (  # noqa: E402
    review_semantic_gates, review_fact_evidence_binding)

C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FB = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
          "/.mai_runtime/scratch/d5fb")
PACKS = (("d5_103999_s3_submission.zip", "103999"),
         ("d5_s3_submission_109168.zip", "109168"),
         ("d5_s3_submission_109491.zip", "109491"))
CONFIRMED = {"QAD5-0028", "QAD5-0036", "QAD5-0037", "QAD5-0041",
             "QAD5-0044", "QAD5-0049", "QAD5-0062"}


def main() -> int:
    cases = {}
    for zn, pkg in PACKS:
        with zipfile.ZipFile(C / zn) as zf:
            names = zf.namelist()
            for n in names:
                if n.endswith("candidates.jsonl"):
                    for line in zf.read(n).decode("utf-8").splitlines():
                        if line.strip():
                            r = json.loads(line)
                            cid = r["case"]["case_id"]
                            snap = ""
                            sn = f"context_snapshots/{cid}.snapshot.txt"
                            if sn in names:
                                snap = zf.read(sn).decode("utf-8")
                            cases[cid] = {"pkg": pkg, "case": r["case"],
                                          "snap": snap}
    # NLI 通过/未通过
    nli = {}
    with open(FB / "D5_逐题结果_合并.csv", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            nli[row["case_id"]] = row["status"]
    hits = {}
    for cid, d in cases.items():
        c = d["case"]
        f = review_semantic_gates(
            question=c.get("question") or "",
            key_facts=c.get("key_facts") or [],
            evidence_text=d["snap"],
            evidence_spans=[k.get("evidence_span", "")
                            for k in (c.get("required_citations") or [])]) \
            + review_fact_evidence_binding(
                c.get("key_facts") or [], [d["snap"]])
        if f:
            hits[cid] = [x["code"] for x in f]
    conf_hits = sorted(CONFIRMED & set(hits))
    conf_miss = sorted(CONFIRMED - set(hits))
    passed = {c for c, st in nli.items() if st == "PASS"} & set(cases)
    failed = {c for c, st in nli.items() if st != "PASS"} & set(cases)
    fp = sorted(passed & set(hits))
    new_catch = sorted(failed - CONFIRMED & set(hits))
    print(f"285 题跑门：命中 {len(hits)}｜已确认反例 {len(conf_hits)}/7 "
          f"（漏 {conf_miss}）")
    print("命中码分布:", dict(Counter(x for v in hits.values() for x in v)))
    print(f"NLI 通过题误伤 {len(fp)}/{len(passed)}：{fp[:8]}")
    print(f"疑似判定器题新命中（除已确认 7 例）{len(new_catch)}：{new_catch[:8]}")
    out = {"hits": {k: v for k, v in sorted(hits.items())},
           "confirmed_hit": conf_hits, "confirmed_miss": conf_miss,
           "false_positive_on_nli_pass": fp,
           "new_catch_on_verifier_suspect": new_catch}
    (C / "customer-private/revision_d5_r2_110089/"
     "gate_regression_285_110089.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    print("回归报告: gate_regression_285_110089.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
