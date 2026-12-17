# -*- coding: utf-8 -*-
"""109562-①：新规则未拦的 66 条历史拒答逐条定性（零模型调用）。"""
from __future__ import annotations

import importlib.util
import json
import re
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
SCRATCH = Path.home() / ("maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
                         "/.mai_runtime/scratch")
with zipfile.ZipFile(CWD / "d3_batch_final_109491.zip") as zf:
    tasks = {t["task_id"]: t for t in json.loads(
        zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
st = json.loads(sorted((CWD / "customer-private/gen_run/batch_exec_d3_108836")
                       .glob("run-d3-108836-*/summary.json"))[-1]
                .read_text(encoding="utf-8"))

_TITLE = re.compile(r"《[^》]{4,40}》")


def title(doc_id: str) -> str:
    mts = _TITLE.findall(docs.get(doc_id, "")[:600])
    return mts[0] if mts else docs.get(doc_id, "")[:40].replace("\n", " ")


rows = []
for o in st["outcomes"]:
    if o["outcome"] != "model_refused":
        continue
    t = tasks[o["task_id"]]
    v = bridge_consumption_verdict(t["bridge_key"], t["a_criterion"], t["b_consume"])
    if not v["passed"]:
        continue  # 已被 109545 门拦住
    rows.append({"task_id": o["task_id"], "key": t["bridge_key"],
                 "title_a": title(t["doc_a_id"]), "title_b": title(t["doc_b_id"]),
                 "a": t["a_criterion"][:70], "y": t["a_yields"][:60],
                 "b": t["b_consume"][:70],
                 "detail": (o.get("detail") or "")[:160]})
print(f"未拦拒答：{len(rows)}")
out = SCRATCH / "uncaught66_109562.jsonl"
out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
               encoding="utf-8")
print("keys:", Counter(r["key"] for r in rows).most_common(20))
for r in rows[:14]:
    print(f"\n{r['task_id']} key={r['key']!r}")
    print(f"  A: {r['title_a']}｜B: {r['title_b']}")
    print(f"  def: {r['a']}")
    print(f"  b  : {r['b']}")
    print(f"  模型: {r['detail'][:110]}")
