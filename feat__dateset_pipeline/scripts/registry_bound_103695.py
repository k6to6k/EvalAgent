"""103695：权威占用集合精确化——上界/异常号来源/空闲段（只读）。"""
import json, re, zipfile
from pathlib import Path
CP = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
ROOT = Path("/home/meta/maifast/private_corpora")
CID = re.compile(r"QAD1-(\d{4})")

occ: dict[int, set[str]] = {}
def add(n: int, src: str) -> None:
    occ.setdefault(n, set()).add(src)

# gen_run 全部（含 B22/8192 系列——失败占号也纳入）
for f in CP.joinpath("gen_run").rglob("*.jsonl"):
    if f.name in ("candidates.jsonl", "generation_failures.jsonl", "provider_calls.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            c = r.get("case") or r
            m = re.fullmatch(r"QAD1-(\d{4})", str(c.get("case_id") or ""))
            if m:
                add(int(m.group(1)), f"gen_run/{f.relative_to(CP/'gen_run')}")
# 受控根 + 98689 zip（复用 audit 逻辑简要重扫）
for f in ROOT.rglob("candidates.jsonl"):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                r = json.loads(line); c = r.get("case") or r
            except Exception:
                continue
            m = re.fullmatch(r"QAD1-(\d{4})", str(c.get("case_id") or ""))
            if m:
                add(int(m.group(1)), f"root/{f.relative_to(ROOT)}")
with zipfile.ZipFile(ROOT / "s4-handoff-20261126/original/实际题目交付_李悦审阅_98689.zip") as zf:
    for n in zf.namelist():
        if n.endswith(".jsonl"):
            for line in zf.read(n).decode("utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    m = re.fullmatch(r"QAD1-(\d{4})", str(r.get("case_id") or ""))
                    if m:
                        add(int(m.group(1)), "98689zip")

nums = sorted(occ)
print("占用号总数:", len(nums), "| 最小:", nums[0], "| 最大:", nums[-1])
print(">0111 的占用号:", [n for n in nums if n > 111])
for n in nums:
    if n > 130 or n == 9999:
        print(f"  异常/高位号 {n}: {sorted(occ[n])[:3]}")
print("0112..0130 段空缺:", [n for n in range(112, 131) if n not in occ])
# 本批 72 题清单（run 目录 candidates）
batch = {}
for rd in sorted((ROOT / "d1_batch_103493/runs").glob("run-103493-*")):
    f = rd / "candidates.jsonl"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                c = r.get("case") or {}
                batch[int(re.search(r"\d{4}", c["case_id"]).group())] = rd.name
print("本批题数:", len(batch), "| 本批号段:", min(batch), "..", max(batch))
