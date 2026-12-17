# -*- coding: utf-8 -*-
"""109545-②：桥接弱关联特征量化（拒答 vs 通过，零模型调用）。"""
from __future__ import annotations

import json
import re
import zipfile
from collections import Counter
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FREEZE = CWD / "d3_batch_final_109491.zip"
RUN = CWD / "customer-private/gen_run/batch_exec_d3_108836"

#: 行政公文体万能短语——出现在几乎所有法规中，作为桥键=零领域信息
BOILERPLATE = {
    "在中华人民共和国境内", "法规和国家有关规定", "国家有关规定",
    "有关法律、行政法规", "法律法规", "有关规定", "国务院有关部门",
    "依法", "本法", "本办法", "本规定", "本条例",
}


def bigrams(s: str) -> set[str]:
    s = re.sub(r"[\s，。、；：（）()《》“”\"'\d]+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else set()


def features(t: dict) -> dict:
    key = t["bridge_key"]
    a, y, b = t["a_criterion"], t["a_yields"], t["b_consume"]
    # 桥键卫生
    malformed = bool(re.match(r"^[的之或在并和与]", key)) or len(key) < 2 \
        or bool(re.search(r"[，。；：、]", key))
    boiler = key in BOILERPLATE
    # 领域一致性：hop1 定义语境 vs hop2 消费语境 的字符二元组 Jaccard
    ba, bb = bigrams(a) | bigrams(y), bigrams(b)
    key_bg = bigrams(key)
    inter = len(ba & bb - key_bg)
    union = len(ba | bb) or 1
    jac = inter / union
    return {"malformed": malformed, "boiler": boiler, "jac": round(jac, 4),
            "inter": inter}


def main() -> None:
    with zipfile.ZipFile(FREEZE) as zf:
        tasks = {t["task_id"]: t for t in json.loads(
            zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
    st = json.loads(sorted(RUN.glob("run-d3-108836-*/summary.json"))[-1]
                    .read_text(encoding="utf-8"))
    rows = []
    for o in st["outcomes"]:
        t = tasks[o["task_id"]]
        f = features(t)
        rows.append({"task_id": o["task_id"], "outcome": o["outcome"],
                     "key": t["bridge_key"], **f})
    ref = [r for r in rows if r["outcome"] == "model_refused"]
    acc = [r for r in rows if r["outcome"] == "accepted"]
    other = [r for r in rows if r["outcome"] not in ("model_refused", "accepted")]

    print("malformed/boiler 命中：")
    print("  refused:", sum(1 for r in ref if r["malformed"] or r["boiler"]), "/", len(ref))
    print("  accepted:", sum(1 for r in acc if r["malformed"] or r["boiler"]), "/", len(acc))

    print("\nJaccard 分布（分位数）：")
    for label, grp in (("refused", ref), ("accepted", acc)):
        js = sorted(r["jac"] for r in grp)
        n = len(js)
        print(f"  {label}: p10={js[n//10]:.3f} p25={js[n//4]:.3f} "
              f"p50={js[n//2]:.3f} p75={js[3*n//4]:.3f} p90={js[9*n//10]:.3f}")

    # 关键任务特征
    for tid in ("D3R109168-T104", "D3R109168-T098", "D3R109168-T005"):
        r = next(x for x in rows if x["task_id"] == tid)
        print("\n", tid, r)

    # 阈值扫描（jac < τ 且非 malformed/boiler 也拒）
    print("\n阈值扫描（拒=malformed|boiler|jac<τ）：")
    for tau in (0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10, 0.12):
        hit_r = sum(1 for r in ref if r["malformed"] or r["boiler"] or r["jac"] < tau)
        hit_a = sum(1 for r in acc if r["malformed"] or r["boiler"] or r["jac"] < tau)
        print(f"  τ={tau:.2f}: 拦拒答 {hit_r}/125（{hit_r/125:.0%}）｜误伤通过 {hit_a}/81（{hit_a/81:.0%}）")

    # 通过侧 jac 最低的样本（看误伤风险）
    low = sorted(acc, key=lambda r: r["jac"])[:8]
    print("\naccepted 低 jac 样本：")
    for r in low:
        print(f"  {r['task_id']} jac={r['jac']:.3f} key={r['key']}")


if __name__ == "__main__":
    main()
