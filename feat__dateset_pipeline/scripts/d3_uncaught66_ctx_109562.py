# -*- coding: utf-8 -*-
"""109562-①：66 条未拦拒答的键锚定上下文（零模型调用）。"""
from __future__ import annotations

import json
import re
import zipfile
from collections import Counter
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
SCRATCH = Path.home() / ("maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                         "/.mai_runtime/scratch")
rows = [json.loads(l) for l in
        (SCRATCH / "uncaught66_109562.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()]
with zipfile.ZipFile(CWD / "d3_batch_final_109491.zip") as zf:
    tasks = {t["task_id"]: t for t in json.loads(
        zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}

PENALTY = re.compile(r"(责令|警告|罚款|处分|处罚|吊销|没收|追究|依法给予|情节严重)")


def classify(t: dict) -> tuple[str, str]:
    key, b = t["bridge_key"], t["b_consume"]
    i = b.find(key)
    if i < 0:
        return "KEY_NOT_IN_WINDOW", ""
    ctx = b[max(0, i - 24):i + len(key) + 24].replace("\n", " ")
    left = b[max(0, i - 16):i]
    right = b[i + len(key):i + len(key) + 16]
    if re.search(r"[、，]", left[-1:] or "") and re.search(r"[、，等]", right[:1] or ""):
        return "ENUM", ctx
    if re.search(r"(对|给予|追究).{0,6}$", left) and PENALTY.search(right):
        return "PENALTY_ROLE", ctx
    if PENALTY.search(left) and re.search(r"(人员|负责人)", key[-2:]):
        return "PENALTY_ROLE", ctx
    if re.match(r"(和|或)", right):
        return "COORD", ctx
    return "OTHER", ctx


stat = Counter()
samples: dict[str, list] = {}
for r in rows:
    t = tasks[r["task_id"]]
    cls, ctx = classify(t)
    stat[cls] += 1
    samples.setdefault(cls, []).append((r["task_id"], r["key"], ctx))
print("形态分布：", stat)
for cls in ("ENUM", "PENALTY_ROLE", "COORD", "KEY_NOT_IN_WINDOW", "OTHER"):
    print(f"\n== {cls} ==")
    for tid, key, ctx in samples.get(cls, [])[:12]:
        print(f"  {tid} {key!r}: …{ctx}…")
