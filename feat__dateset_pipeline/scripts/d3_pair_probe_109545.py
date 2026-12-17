# -*- coding: utf-8 -*-
"""109545-②：同键跨类样本对比（找确定性判据，零模型调用）。"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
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
by_tid = {o["task_id"]: o for o in st["outcomes"]}

_TITLE = re.compile(r"《[^》]{4,40}》")


def title(doc_id: str) -> str:
    head = docs.get(doc_id, "")[:600]
    mts = _TITLE.findall(head)
    return mts[0] if mts else head[:60].replace("\n", " ")


def show(tid: str) -> None:
    t, o = tasks[tid], by_tid[tid]
    print(f"\n== {tid}｜{o['outcome']}｜key={t['bridge_key']} ==")
    print(f"  A[{t['doc_a_id'][:20]}] {title(t['doc_a_id'])}")
    print(f"  B[{t['doc_b_id'][:20]}] {title(t['doc_b_id'])}")
    print(f"  a_yields : {t['a_yields'][:110]}")
    print(f"  b_consume: {t['b_consume'][:110]}")


# 同键跨类：合规管理 / 单位负责人 / 天然气 / 农产品
keymap: dict[str, dict[str, str]] = {}
for tid, o in by_tid.items():
    k = tasks[tid]["bridge_key"]
    keymap.setdefault(k, {})[o["outcome"]] = tid
for k in ("合规管理", "单位负责人", "天然气", "农产品"):
    pair = keymap.get(k, {})
    for oc in ("model_refused", "accepted"):
        if oc in pair:
            show(pair[oc])
# 重点反例
for tid in ("D3R109168-T104", "D3R109168-T098", "D3R109168-T005"):
    show(tid)
# 通过对照抽查（含低 jac 的）
for tid in ("D3R109168-T161", "D3R109168-T124", "D3R109168-T217"):
    show(tid)
