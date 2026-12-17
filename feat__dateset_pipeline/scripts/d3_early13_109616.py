# -*- coding: utf-8 -*-
"""109616：核清 D3 早期 13 道实际题号与有效版本（零模型调用，只读）。"""
from __future__ import annotations

import json
from pathlib import Path

CWD = Path.home() / "maifast" / "files" / "projects" / "PRJ-20261015104315"
GEN_RUN = CWD / "customer-private" / "gen_run"
SCRATCH = Path.home() / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch"

rows = {}
for p in GEN_RUN.rglob("candidates.jsonl"):
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        cid = (r.get("case") or {}).get("case_id") or r.get("case_id")
        if not (cid and cid.startswith("QAD3-")):
            continue
        num = int(cid.split("-")[1])
        if num <= 28:  # 早期号段 0014..0028
            md = (r.get("case") or {}).get("metadata") or {}
            rec = rows.setdefault(cid, {"case_id": cid, "files": set(),
                                        "revisions": set(), "question": ""})
            rec["files"].add(str(p.relative_to(GEN_RUN))[:90])
            rec["question"] = ((r.get("case") or {}).get("question") or "")[:60]
            for key in ("revision", "revision_id", "version"):
                if md.get(key):
                    rec["revisions"].add(str(md[key]))
            tr = r.get("trace") or {}
            for key in ("revision", "run_id"):
                if tr.get(key):
                    rec["revisions"].add(f"run:{tr[key]}" if key == "run_id" else str(tr[key]))

out = []
for cid in sorted(rows):
    rec = rows[cid]
    rec["files"] = sorted(rec["files"])
    rec["revisions"] = sorted(rec["revisions"])
    out.append(rec)
    print(cid, "| files:", len(rec["files"]), "| rev:", rec["revisions"][:3],
          "| q:", rec["question"][:40])
print("\n早期实际题号数：", len(out), "｜号段：",
      out[0]["case_id"], "..", out[-1]["case_id"] if out else "-")
missing = [f"QAD3-{n:04d}" for n in range(14, 29)
           if f"QAD3-{n:04d}" not in rows]
print("0014..0028 缺号：", missing)
(SCRATCH / "d3_early13_109616.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
print("saved")
