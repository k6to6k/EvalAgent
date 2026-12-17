# -*- coding: utf-8 -*-
"""110015：现有 D1 候选题面/改写/参考答案/证据长度统计（零模型调用）。

口径：既有 262 候选（不含执行中批 d1_supply_exec_110015）；参考答案=
case.answer_points ∪ 修订 new_facts（r2/r3/r4）；证据=gold_spans；>500 字
分别计数（题面/改写/答案/证据分开计）。输出
customer-private/D1候选题面长度统计_110015.json。
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path.home() / "maifast/private_corpora"
C = Path.home() / "maifast/files/projects/PRJ-20261015104315"
RUN = ROOT / "d1_supply_exec_110015"
OUT = C / "customer-private/D1候选题面长度统计_110015.json"


def main() -> int:
    cands: dict[str, dict] = {}
    for f in ROOT.glob("**/candidates.jsonl"):
        if RUN in f.parents:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            cid = r["case"]["case_id"]
            if not cid.startswith("QAD1-"):
                continue
            if cid in cands:
                old = cands[cid]["case"]
                for k in ("question", "paraphrases", "gold_spans",
                          "answer_points"):
                    if not old.get(k) and r["case"].get(k):
                        old[k] = r["case"][k]
            else:
                cands[cid] = r
    facts: dict[str, list] = {}
    for rev in ("revision_r2_96642", "revision_r3_97570", "revision_r4_109914"):
        fs = sorted((C / "customer-private" / rev).glob("candidates_*.json"))
        if not fs:
            continue
        for r in json.loads(fs[0].read_text(encoding="utf-8")):
            if r.get("unit_id"):
                facts[r["unit_id"]] = r.get("new_facts") or []
    q_rows, p_rows, ans_rows, ev_rows = [], [], [], []
    for cid, r in sorted(cands.items()):
        c = r["case"]
        if len(c.get("question") or "") > 500:
            q_rows.append((cid, len(c["question"])))
        for i, p in enumerate(c.get("paraphrases") or []):
            if len(p) > 500:
                p_rows.append((cid, i, len(p)))
        ap = c.get("answer_points") or facts.get(cid, [])
        ans_len = sum(len(str(x)) for x in ap)
        if ans_len > 500:
            ans_rows.append((cid, ans_len, len(ap)))
        ev_len = sum(len(g.get("span", "")) for g in c.get("gold_spans") or [])
        if ev_len > 500:
            ev_rows.append((cid, ev_len, len(c.get("gold_spans") or [])))
    OUT.write_text(json.dumps({
        "scope": "既有 262 候选（不含执行中批次）；参考答案=answer_points∪修订"
                 " new_facts（r2/r3/r4）；证据=gold_spans",
        "total": len(cands),
        "question_over_500": {"count": len(q_rows), "rows": q_rows},
        "paraphrase_over_500": {"count": len(p_rows), "rows": p_rows},
        "answer_over_500": {"count": len(ans_rows), "rows": ans_rows},
        "evidence_over_500": {"count": len(ev_rows), "rows": ev_rows},
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{len(cands)} 候选｜题面>500：{len(q_rows)}｜改写>500：{len(p_rows)}"
          f"｜参考答案>500：{len(ans_rows)}｜证据>500：{len(ev_rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
