# -*- coding: utf-8 -*-
"""109562-①：v2 后残余 51 条未拦拒答定性分档（零模型调用）。

分档口径（离线确定性，不作为门）：
- B 全文键出现次数（去形态命中后）：≥3 处视为「概念在 B 反复使用」→
  两侧原文可能支撑（模型误拒候选，留模型/S3 复核）；
  ==1 处视为「单次附带命中」→ 确实缺桥接（同名异实，形态不可稳定判定）；
  2 处为中间档。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.d3_mining import (  # noqa: E402
    bridge_consumption_verdict)

_spec = importlib.util.spec_from_file_location(
    "d3_specs_109168", REPO / "scripts/d3_specs_109168.py")
m = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("d3_specs_109168", m)
_spec.loader.exec_module(m)
docs = m.load_corpus()

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
with zipfile.ZipFile(CWD / "d3_batch_final_109491.zip") as zf:
    tasks = {t["task_id"]: t for t in json.loads(
        zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
st = json.loads(sorted((CWD / "customer-private/gen_run/batch_exec_d3_108836")
                       .glob("run-d3-108836-*/summary.json"))[-1]
                .read_text(encoding="utf-8"))

buckets = {"recurring>=3": [], "mid=2": [], "single=1": []}
for o in st["outcomes"]:
    if o["outcome"] != "model_refused":
        continue
    t = tasks[o["task_id"]]
    if not bridge_consumption_verdict(t["bridge_key"], t["a_criterion"],
                                      t["b_consume"])["passed"]:
        continue  # v1/v2 已拦
    occ = docs.get(t["doc_b_id"], "").count(t["bridge_key"])
    slot = buckets["recurring>=3" if occ >= 3 else "mid=2" if occ == 2 else "single=1"]
    slot.append({"task_id": o["task_id"], "key": t["bridge_key"], "occ_in_b": occ})
for k, v in buckets.items():
    print(f"{k}: {len(v)}")
print("single 样例：", [(x['task_id'], x['key']) for x in buckets["single=1"][:10]])
print("recurring 样例：", [(x['task_id'], x['key']) for x in buckets["recurring>=3"][:10]])
out = Path.home() / ("maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                     "/.mai_runtime/scratch/uncaught51_triage_109562.json")
out.write_text(json.dumps(buckets, ensure_ascii=False, indent=1), encoding="utf-8")
