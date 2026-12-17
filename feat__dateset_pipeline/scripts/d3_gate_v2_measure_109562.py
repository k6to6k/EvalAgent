# -*- coding: utf-8 -*-
"""109562-①：门 v2 在 220 实发 + 76 复筛保留上的度量与回归（零模型调用）。"""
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
with zipfile.ZipFile(CWD / "d3_batch_final_109491.zip") as zf:
    tasks = {t["task_id"]: t for t in json.loads(
        zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
st = json.loads(sorted((CWD / "customer-private/gen_run/batch_exec_d3_108836")
                       .glob("run-d3-108836-*/summary.json"))[-1]
                .read_text(encoding="utf-8"))
# 109545 复筛保留 76（送审包内）
with zipfile.ZipFile(CWD / "qad3_s3_submission_109545.zip") as zf:
    kept76 = {json.loads(x)["trace"]["task_id"] for x in
              zf.read("candidates.jsonl").decode("utf-8").splitlines() if x.strip()}
uncaught66 = {json.loads(l)["task_id"] for l in
              (Path.home() / ("maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                              "/.mai_runtime/scratch/uncaught66_109562.jsonl"))
              .read_text(encoding="utf-8").splitlines() if l.strip()}

hit66, hit76, hit_acc_all, hit_ref_all = [], [], 0, 0
ref_dist, acc_dist = Counter(), Counter()
for o in st["outcomes"]:
    t = tasks[o["task_id"]]
    v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"], t["b_consume"])
    tid = o["task_id"]
    if tid in uncaught66 and not v["passed"]:
        hit66.append((tid, v["reasons"]))
    if tid in kept76 and not v["passed"]:
        hit76.append((tid, t["bridge_key"], v["reasons"]))
    if o["outcome"] == "model_refused" and not v["passed"]:
        hit_ref_all += 1
        ref_dist.update(v["reasons"])
    if o["outcome"] == "accepted" and not v["passed"]:
        hit_acc_all += 1
        acc_dist.update(v["reasons"])
print(f"66 未拦拒答 → v2 新拦 {len(hit66)}")
for tid, rs in hit66:
    print("  ✓", tid, rs)
print(f"\n76 复筛保留 → v2 新拦 {len(hit76)}（应为 0 或逐条核对）")
for x in hit76:
    print("  ✗", x)
print(f"\n220 全量：拒答侧拦 {hit_ref_all}/125｜通过侧拦 {hit_acc_all}/81")
print("拒答侧原因：", ref_dist)
print("通过侧原因：", acc_dist)
