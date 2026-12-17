# -*- coding: utf-8 -*-
"""109545-②：125 条 model_refused 归因分析（零模型调用，只读）。"""
from __future__ import annotations

import json
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

CWD = Path.home() / "maifast/files/projects/PRJ-20261015104315"
FREEZE = CWD / "d3_batch_final_109491.zip"
RUN = CWD / "customer-private/gen_run/batch_exec_d3_108836"


def main() -> None:
    with zipfile.ZipFile(FREEZE) as zf:
        tasks = {t["task_id"]: t for t in json.loads(
            zf.read("d3_batch_final_109491_tasks_detail.json"))["tasks"]}
    st = json.loads(sorted(RUN.glob("run-d3-108836-*/summary.json"))[-1]
                    .read_text(encoding="utf-8"))
    by_tid = {o["task_id"]: o for o in st["outcomes"]}

    ref = [o for o in st["outcomes"] if o["outcome"] == "model_refused"]
    acc = [o for o in st["outcomes"] if o["outcome"] == "accepted"]
    print(f"refused {len(ref)} | accepted {len(acc)}")

    # 按 bridge_source（链来源）分组
    g_ref = Counter(tasks[o["task_id"]]["bridge_source"] for o in ref)
    g_acc = Counter(tasks[o["task_id"]]["bridge_source"] for o in acc)
    print("\n按链来源：")
    for src in sorted(set(g_ref) | set(g_acc)):
        r, a = g_ref.get(src, 0), g_acc.get(src, 0)
        print(f"  {src}: refused {r} / accepted {a}（拒答率 {r/(r+a):.0%}）")

    # bridge_key 分布
    bk_ref = Counter(tasks[o["task_id"]]["bridge_key"] for o in ref)
    bk_acc = Counter(tasks[o["task_id"]]["bridge_key"] for o in acc)
    print("\n拒答 top bridge_key:", bk_ref.most_common(12))
    print("通过 top bridge_key:", bk_acc.most_common(12))

    # 拒答 detail 主题聚类（关键词粗分）
    def cluster(detail: str) -> str:
        d = (detail or "").lower()
        if "unrelated" in d or "different domains" in d or "different topics" in d:
            return "docs-unrelated"
        if "no shared" in d or "not shared" in d or "no common" in d:
            return "no-shared-entity"
        if "cannot" in d and ("bridge" in d or "connect" in d or "link" in d):
            return "cannot-bridge"
        return "other"
    print("\n拒答原因粗聚：", Counter(cluster(o.get("detail") or "") for o in ref))

    # 逐任务明细落盘（供逐跳复核）
    rows = []
    for o in st["outcomes"]:
        t = tasks[o["task_id"]]
        rows.append({
            "task_id": o["task_id"], "outcome": o["outcome"],
            "case_id": o.get("case_id"),
            "bridge_source": t["bridge_source"], "bridge_key": t["bridge_key"],
            "chain_id": t["chain_id"],
            "doc_a_id": t["doc_a_id"], "doc_b_id": t["doc_b_id"],
            "a_criterion": t["a_criterion"][:80],
            "a_yields": t["a_yields"][:80],
            "b_consume": t["b_consume"][:80],
            "detail": (o.get("detail") or "")[:200],
        })
    out = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e"
               "/.mai_runtime/scratch/d3_outcomes_109545.jsonl")
    out.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                   encoding="utf-8")
    print(f"\n明细已落盘 {out}")

    # 反例/正例重点任务全字段
    for tid in ("D3R109168-T104", "D3R109168-T098", "D3R109168-T005"):
        t = tasks[tid]
        print(f"\n== {tid}（{by_tid[tid]['outcome']}）==")
        for k in ("bridge_source", "bridge_key", "chain_id", "a_criterion",
                  "a_yields", "b_consume", "question"):
            print(f"  {k}: {str(t.get(k))[:220]}")


if __name__ == "__main__":
    main()
