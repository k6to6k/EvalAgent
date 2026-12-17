# -*- coding: utf-8 -*-
"""103975：交付打包（cwd zip，含解压复验与凭据扫描）。"""
import hashlib
import json
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

OUT = Path.home() / "maifast/private_corpora/d5_prep_103975"
SCR = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103975")
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
now = datetime.now(timezone.utc).isoformat()

stage = SCR / "deliver_103975"
if stage.exists():
    shutil.rmtree(stage)
stage.mkdir(parents=True)
readme = f"""# 103975 交付：QA-D5 多领域汇总问答任务离线准备与冻结（零模型调用）

- 实际就绪：43 题（北京市政策文件 35 / K8s 中文手册 8；单文档独立汇总任务）。
- 材料：库外池 PUBLIC 池（逐篇 license/text 文件 sha256 对账）；模型处理授权依据 99836
  （PUBLIC 池文档模型处理，02_授权核查.json 可溯；QA-D2 99836 同源已执行 20 请求）；
  实际生成使用新批授权。
- 每题列明：题面所问维度（intent 枚举）、对应主体（句内主体或发文主体，逐字∈span）、
  必要条件/例外口径（仅限快照，不靠常识补齐）、逐项可定位原文（fact==evidence_span 逐字）。
- S3 三类问题检查全过：漏答（维度一一覆盖）/主体误绑（主体∈span+doc 内近重复 span 去重）/
  无依据例外结论（例外语形须原文规范锚+句长≥20）；另加 span 逐字∈快照、跨任务 4-gram
  独立性≤40%、QA-D2 已用 20 docs 整篇避开。
- 预算（plan_d5_gen 真实渲染复算，chars_per_token=2.2）：Σest=176,672；
  Σprojected=537,782（est+8192×43+5% 余量 8,834）——供整批确认的新批授权规划值。
- 冻结清单：frozen_manifest_103975.json（43 项逐项授权依据+prompt/快照指纹+est）。
- D6 标注回流与 D7 派生接入照常推进（本准备不改动其流程）。
- 生成时间（UTC）：{now}
"""
(stage / "README.md").write_text(readme, encoding="utf-8", newline="\n")
for f in ("prep_report_103975.json", "plan_d5_gen_103975.json",
          "frozen_manifest_103975.json", "specs_d5_103975.jsonl"):
    shutil.copy2(OUT / f, stage / f)
sums = []
for p in sorted(stage.rglob("*")):
    if p.is_file():
        sums.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage).as_posix()}")
(stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
zpath = CWD / "d5_103975_prep_freeze.zip"
if zpath.exists():
    zpath.unlink()
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage).as_posix())
print("zip:", zpath)
print("sha256:", hashlib.sha256(zpath.read_bytes()).hexdigest(), "| size:", zpath.stat().st_size)

# ---- 解压复验 + 凭据扫描
import tempfile
ok, fail = [], []
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    with zipfile.ZipFile(zpath) as zf:
        zf.extractall(td)
    for line in (td / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        sha, rel = line.split("  ", 1)
        got = hashlib.sha256((td / rel).read_bytes()).hexdigest()
        (ok if got == sha else fail).append(f"SUMS {rel}")
    fm = json.loads((td / "frozen_manifest_103975.json").read_text(encoding="utf-8"))
    plan = json.loads((td / "plan_d5_gen_103975.json").read_text(encoding="utf-8"))
    rep = json.loads((td / "prep_report_103975.json").read_text(encoding="utf-8"))
    specs = [l for l in (td / "specs_d5_103975.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    cond = (fm["ready"] == 43 and len(specs) == 43
            and plan["totals"]["projected_total"] == 537782
            and plan["zero_model_calls"] and fm["model_calls"] == 0
            and rep["model_calls"] == 0
            and all(len(t["authorization_basis"]) == 3 for t in fm["tasks"])
            and sum(1 for t in fm["tasks"] if t["domain"] == "bj") == 35
            and sum(1 for t in fm["tasks"] if t["domain"] == "k8s") == 8)
    (ok if cond else fail).append("冻结口径（43 题/35+8/Σprojected 537,782/零调用/逐项授权 3 层）")
    hits = []
    for p in td.rglob("*"):
        if p.is_file():
            t = p.read_text(encoding="utf-8", errors="ignore")
            for pat in ("glpat-", "ai_user:", "password="):
                if pat in t:
                    hits.append(f"{p.name}:{pat}")
            # token= 凭据形态——排除公开预算参数名 chars_per_token=
            import re as _re
            for m in _re.finditer(r"(?<!chars_per_)token=", t):
                hits.append(f"{p.name}:token=")
                break
    (ok if not hits else fail).append("凭据扫描零命中" if not hits else f"凭据命中 {hits[:3]}")
print(f"复验：通过 {len(ok)} / 失败 {len(fail)}")
for o in ok:
    print("  ✓", o)
for f in fail:
    print("  ✗", f)
raise SystemExit(0 if not fail else 1)
