# -*- coding: utf-8 -*-
"""109545-②：桥接门在 220 实发任务上的离线度量 + 确认例回归（零模型调用）。"""
from __future__ import annotations

import json
import sys
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    bridge_consumption_verdict)

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FREEZE = CWD / "d3_batch_final_109491.zip"
RUN = CWD / "customer-private/gen_run/batch_exec_d3_108836"

CONFIRMED_NEG = ["D3R109168-T104", "D3R109168-T098", "D3R109168-T005",
                 "D3R109168-T212", "D3R109168-T193"]
CONFIRMED_POS = ["D3R109168-T190", "D3R109168-T124", "D3R109168-T161",
                 "D3R109168-T219", "D3R109168-T217"]


def main() -> None:
    with zipfile.ZipFile(FREEZE) as zf:
        tasks = {t["task_id"]: t for t in json.loads(
            zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
    st = json.loads(sorted(RUN.glob("run-d3-108836-*/summary.json"))[-1]
                    .read_text(encoding="utf-8"))

    print("== 确认反例（应全拦）==")
    neg_ok = True
    for tid in CONFIRMED_NEG:
        t = tasks[tid]
        v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"],
                                       t["b_consume"])
        neg_ok &= not v["passed"]
        print(f"  {tid} key={t['bridge_key']!r} → {v}")
    print("== 确认正例（应全过）==")
    pos_ok = True
    for tid in CONFIRMED_POS:
        t = tasks[tid]
        v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"],
                                       t["b_consume"])
        pos_ok &= v["passed"]
        print(f"  {tid} key={t['bridge_key']!r} → {v}")
    print(f"\n反例拦截 {neg_ok}｜正例放行 {pos_ok}")

    rows = []
    for o in st["outcomes"]:
        t = tasks[o["task_id"]]
        v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"],
                                       t["b_consume"])
        rows.append({"task_id": o["task_id"], "outcome": o["outcome"], **v})
    ref = [r for r in rows if r["outcome"] == "model_refused"]
    acc = [r for r in rows if r["outcome"] == "accepted"]
    oth = [r for r in rows if r["outcome"] not in ("model_refused", "accepted")]
    print(f"\n门对 220 实发任务：")
    print(f"  拒答 125：拦 {sum(1 for r in ref if not r['passed'])}")
    print(f"  通过 81：拦 {sum(1 for r in acc if not r['passed'])}")
    print(f"  其他 14：拦 {sum(1 for r in oth if not r['passed'])}")
    print("  拦截原因分布（拒答侧）：",
          Counter(rn for r in ref if not r["passed"] for rn in r["reasons"]))
    print("  拦截原因分布（通过侧）：",
          Counter(rn for r in acc if not r["passed"] for rn in r["reasons"]))
    # 通过侧被拦样本（误伤审查）
    print("\n通过侧被拦样本：")
    for r in acc:
        if not r["passed"]:
            t = tasks[r["task_id"]]
            print(f"  {r['task_id']} key={t['bridge_key']!r} reasons={r['reasons']}")


if __name__ == "__main__":
    main()
