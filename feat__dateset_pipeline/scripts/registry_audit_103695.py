"""103695：完整权威登记范围构建（只读）——找出本批 0040..0111 的实际重叠。

登记来源（纳入后续批次/修订/转换映射/失败占号）：
  ① 98689 zip 39 题（权威最新完整版）
  ② 受控根 runs 5 题 + supplement-32 链 + revision_r2
  ③ customer-private gen_run 下全部 candidates（历史批次产物）
  ④ customer-private 主记录（98699）各 exec 提到的 QAD1 题号
  ⑤ 受控根/客户区 zip 内 QAD1 行（98746/98754 线索）
  ⑥ 仓库 data/ 树（合成链——独立空间，只记录不纳入保险登记）
输出：权威占用号集合 vs 本批 0040..0111 重叠明细。
"""
from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

CP = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
ROOT = Path("/home/meta/maifast/private_corpora")
REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")

CID = re.compile(r"QAD1-\d{4}")
occupied: dict[str, set[str]] = {}  # case_id -> 来源集合

def add(cid: str, source: str) -> None:
    if re.fullmatch(r"QAD1-\d{4}", cid or ""):
        occupied.setdefault(cid, set()).add(source)

# ① 98689 zip
with zipfile.ZipFile(ROOT / "s4-handoff-20261126/original/实际题目交付_李悦审阅_98689.zip") as zf:
    for n in zf.namelist():
        if n.endswith(".jsonl"):
            for line in zf.read(n).decode("utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    add(str(r.get("case_id") or ""), f"98689zip/{n.split('/')[-1]}")
        elif n.endswith(".json"):
            for m in CID.findall(zf.read(n).decode("utf-8")):
                add(m, f"98689zip/{n.split('/')[-1]}")

# ② 受控根 runs/supplement/revision
for f in ROOT.rglob("candidates.jsonl"):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            c = r.get("case") or r
            add(str(c.get("case_id") or ""), f"root/{f.relative_to(ROOT)}")
for d in (ROOT / "qa-d1-supplement-32-98808/cases").glob("QAD1-*"):
    add(d.name, "root/supplement-32")
for m in CID.findall((ROOT / "revision_r2/revision_candidates_r2.json").read_text(encoding="utf-8")):
    add(m, "root/revision_r2")

# ③ customer-private gen_run candidates
for f in CP.rglob("candidates.jsonl"):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                r = json.loads(line)
            except Exception:
                continue
            c = r.get("case") or r
            add(str(c.get("case_id") or ""), f"cp/{f.relative_to(CP)}")

# ④ 主记录全文题号引用
main_rec = CP / "B-2026-11-26_S3接收与大队列准备_98699.json"
for m in CID.findall(main_rec.read_text(encoding="utf-8")):
    add(m, "cp/主记录98699")

# ⑤ 全部 zip 内 jsonl/json（98746/98754 线索）
for base in [ROOT, CP]:
    for f in sorted(base.rglob("*.zip")):
        try:
            with zipfile.ZipFile(f) as zf:
                for n in zf.namelist():
                    if n.endswith((".jsonl", ".json")):
                        try:
                            txt = zf.read(n).decode("utf-8")
                        except Exception:
                            continue
                        src = f"zip:{f.name}/{n}"
                        for m in CID.findall(txt):
                            add(m, src)
        except Exception:
            continue

# ⑥ 仓库 data/（独立合成空间——单独记录）
repo_ids = set()
for f in REPO.glob("data/**/candidates.jsonl"):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                r = json.loads(line)
            except Exception:
                continue
            c = r.get("case") or r
            if (c.get("dataset_id") or "QA-D1") == "QA-D1" and c.get("case_id"):
                repo_ids.add(c["case_id"])

batch_range = {f"QAD1-{i:04d}" for i in range(40, 112)}
ins_scope = {c for c, srcs in occupied.items() if any(s.startswith(("root/", "cp/", "98689", "zip:")) for s in srcs)}
overlap = sorted(batch_range & ins_scope)
print("权威登记范围（保险链空间）总题号:", len(ins_scope))
print("最大已占号:", max(ins_scope) if ins_scope else "-")
print("\n本批 0040..0111 与历史重叠:", len(overlap))
for c in overlap:
    print(f"  {c}: {sorted(occupied[c])[:3]}")
# 重叠号的历史题与本批新题并列核对输出
hist = json.loads(Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103493/history_qad1.json").read_text(encoding="utf-8"))["items"]
hq = {}
for it in hist:
    if it["case_id"]:
        hq.setdefault(it["case_id"], it)
print("\n重叠号历史题面（供核对）:")
for c in overlap:
    q = hq.get(c, {}).get("question", "?")
    print(f"  {c}: {str(q)[:60]}")
print("\nrepo 合成空间题号（独立，不纳入）:", len(repo_ids), "| 示例:", sorted(repo_ids)[:3])
