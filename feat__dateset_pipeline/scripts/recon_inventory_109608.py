# -*- coding: utf-8 -*-
"""109608：登记根与历史候选全量盘点（零模型调用，只读）。"""
from __future__ import annotations

import json
import re
import zipfile
from collections import defaultdict
from pathlib import Path

CWD = Path.home() / "maifast" / "files" / "projects" / "PRJ-20261015104315"
ROOT = Path.home() / "maifast" / "private_corpora"
GEN_RUN = CWD / "customer-private" / "gen_run"
SCRATCH = Path.home() / "maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch"
DS = re.compile(r"^(QAD[1-7]|SEC-D[1-7])-(\d+)$")


def load_cases(paths):
    per = defaultdict(set)
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            cid = (r.get("case") or {}).get("case_id") or r.get("case_id")
            if not cid:
                continue
            m = DS.match(cid)
            if m:
                per[m.group(1)].add(cid)
    return per


def main() -> None:
    reg_paths = []
    for rg in ("registry_qad1", "registry_qad5"):
        rgp = ROOT / rg
        if rgp.exists():
            reg_paths += list(rgp.rglob("candidates.jsonl"))
    per_reg = load_cases(reg_paths)
    print("== 统一登记根 ==")
    for k in sorted(per_reg):
        print(f"  {k}: {len(per_reg[k])} ({min(per_reg[k])}..{max(per_reg[k])})")

    per_gr = load_cases(list(GEN_RUN.rglob("candidates.jsonl")))
    print("== gen_run 候选 ==")
    for k in sorted(per_gr):
        print(f"  {k}: {len(per_gr[k])} ({min(per_gr[k])}..{max(per_gr[k])})")

    per_pk = defaultdict(set)
    for z in CWD.glob("*submission*.zip"):
        try:
            with zipfile.ZipFile(z) as zf:
                for nm in zf.namelist():
                    if nm.endswith("candidates.jsonl"):
                        for line in zf.read(nm).decode("utf-8").splitlines():
                            if line.strip():
                                r = json.loads(line)
                                cid = (r.get("case") or {}).get("case_id") or r.get("case_id")
                                m = DS.match(cid or "")
                                if m:
                                    per_pk[m.group(1)].add(cid)
        except Exception as e:
            print("  zip fail:", z.name, e)
    print("== 送审包候选 ==")
    for k in sorted(per_pk):
        print(f"  {k}: {len(per_pk[k])}")

    union: dict[str, set] = defaultdict(set)
    for src in (per_reg, per_gr, per_pk):
        for k, v in src.items():
            union[k] |= v
    print("== 并集唯一题号 ==")
    for k in sorted(union):
        print(f"  {k}: {len(union[k])} ({min(union[k])}..{max(union[k])})")
    (SCRATCH / "recon_union_109608.json").write_text(
        json.dumps({k: sorted(v) for k, v in union.items()}, ensure_ascii=False),
        encoding="utf-8")
    print("saved")


if __name__ == "__main__":
    main()
