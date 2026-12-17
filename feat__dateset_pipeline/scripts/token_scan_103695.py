"""103695：访问令牌泄露载体扫描（只读，不输出令牌值——仅记录载体/命中数/范围）。

扫描范围：
  ① 本轮 scratch（d1_103493 过程文件/probe 输出/日志）
  ② tempfile 残留（/tmp/tmp* intake probe 输出）
  ③ 受控根 d1_batch_103493（含送审 zip 内容——不解包按文本扫 zip 内 JSON）
  ④ customer-private（回执/stage_103493/历史交付 JSON）
  ⑤ git 历史内容（当前分支全历史 blob——修复 commit e656d2c 是否引入/既有提交是否含）
输出：命中载体清单（路径+命中次数+是否已外发判断依据），令牌值一律不打印。
"""
from __future__ import annotations

import json
import re
import subprocess
import zipfile
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
SCRATCH = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch")
CP = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/customer-private")
BATCH = Path("/home/meta/maifast/private_corpora/d1_batch_103493")

# 令牌特征：gitlab personal access token 形态（不写死具体值，按形态匹配）
PAT = re.compile(r"glpat-[A-Za-z0-9_\-]{20,}")
USERPW = re.compile(r"https://[A-Za-z0-9_\-]+:[A-Za-z0-9_\-]{16,}@")

hits: list[dict] = []

def scan_text(label: str, text: str, path: str) -> None:
    n1 = len(PAT.findall(text)); n2 = len(USERPW.findall(text))
    if n1 or n2:
        hits.append({"carrier": label, "path": path, "glpat_hits": n1, "userpass_url_hits": n2})

def scan_file(p: Path, label: str) -> None:
    try:
        if p.suffix in {".json", ".jsonl", ".txt", ".log", ".md", ".py", ".env", ".sh"} and p.stat().st_size < 20_000_000:
            scan_text(label, p.read_text(encoding="utf-8", errors="ignore"), str(p))
        elif p.suffix == ".zip":
            with zipfile.ZipFile(p) as z:
                for n in z.namelist():
                    if n.endswith((".json", ".jsonl", ".txt", ".md")):
                        scan_text(f"{label}(zip)", f"{p}::{n}", z.read(n).decode("utf-8", errors="ignore"))
    except Exception as e:
        print(f"  [skip] {p}: {type(e).__name__}")

print("== ① scratch ==")
for p in SCRATCH.rglob("*"):
    if p.is_file():
        scan_file(p, "scratch")

print("== ② /tmp tempfile 残留 ==")
for base in Path("/tmp").glob("tmp*"):
    if base.is_dir():
        for p in base.rglob("*"):
            if p.is_file():
                scan_file(p, "tmpfile")

print("== ③ 受控根 d1_batch_103493 ==")
if BATCH.exists():
    for p in BATCH.rglob("*"):
        if p.is_file():
            scan_file(p, "batch")

print("== ④ customer-private（json/txt/md/zip）==")
for p in CP.rglob("*"):
    if p.is_file() and p.suffix in {".json", ".txt", ".md", ".zip"}:
        scan_file(p, "customer-private")

print("== ⑤ git 历史 blob（当前分支全部提交）==")
out = subprocess.run(["git", "-C", str(REPO), "rev-list", "HEAD"], capture_output=True, text=True)
commits = out.stdout.split()
for c in commits:
    files = subprocess.run(["git", "-C", str(REPO), "show", c, "--name-only", "--pretty=format:"],
                           capture_output=True, text=True).stdout.splitlines()
    for f in files:
        blob = subprocess.run(["git", "-C", str(REPO), "show", f"{c}:{f}"], capture_output=True, text=True, errors="ignore")
        if blob.returncode == 0:
            scan_text("git-history", f"commit={c[:10]} file={f}", blob.stdout)

print("\n== 命中汇总（不含令牌值）==")
for h in hits:
    print(json.dumps(h, ensure_ascii=False))
print("total carriers:", len(hits))
