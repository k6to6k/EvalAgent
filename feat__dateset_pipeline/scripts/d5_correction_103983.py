# -*- coding: utf-8 -*-
"""103983：D5 冻结清单三处核正（零模型调用）。

① 授权核正：99836 授权引用限定在原 20 项 D2 SELF_GEN 任务；本批 43 项模型处理授权
   登记为「待本批确认」；逐篇来源许可与署名依据保留。
② 参数核正：统一已验证 D5 配置（GLM-5.3 / temperature 0.2 / seed 20261029 固定 /
   low / max_tokens 8192 / SDK 重试 0）——与 qad5_gen 执行入口常量绑定（103983 已改，
   原 crc32(task_id) 口径留档 98141 不改历史）。
③ 预算核清：真实执行配置复算（2.2 字符/token 依据注明）；核清 537,762 与 537,782 的
   20 tokens 差额（逐任务 ceil 进位累计 vs 总量一次取整）；按执行前瞻口径给规划值与
   建议硬上限。

任务本体不动（43 项与逐题维度/主体/条件例外/证据对应关系保留）；specs/plan 不重建。
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
OUT = Path.home() / "maifast/private_corpora/d5_prep_103975"
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
SCR = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103983")
now = datetime.now(timezone.utc).isoformat()

fm = json.loads((OUT / "frozen_manifest_103975.json").read_text(encoding="utf-8"))
rep = json.loads((OUT / "prep_report_103975.json").read_text(encoding="utf-8"))
plan = json.loads((OUT / "plan_d5_gen_103975.json").read_text(encoding="utf-8"))
assert fm["ready"] == 43 and len(fm["tasks"]) == 43

# ---- ① 授权核正（逐项 authorization_basis 重写；来源许可+署名保留）
for t in fm["tasks"]:
    lic = t["license"]
    if "CC-BY" in lic:
        attribution = ("署名依据：K8s 官方中文文档（CC-BY-4.0）——署名=来源页 source_url"
                       "（registry 逐篇登记，对外分发须保留署名）")
    else:
        attribution = ("出处依据：北京市政府政策文件库（Public Domain·著作权法第五条第一项，"
                       "无署名义务；registry 逐篇登记 source_url 可溯）")
    t["authorization_basis"] = [
        f"材料层-来源许可与署名：{lic}（registry 逐篇登记；{attribution}）",
        "模型处理授权：待本批确认（103983 核正——99836 授权限定于原 20 项 D2 SELF_GEN "
        "任务〔QA-D2_PUBLIC_20题〕，不扩大引用至本批 D5 任务）",
        "调用层：新批授权（103975/103983 均零调用；实际生成待新批确认后执行）",
    ]

# ---- ② 参数核正（最终请求参数绑定；固定 seed）
fm["model_and_protection"] = {
    "model": "GLM-5.3",
    "request_params_binding": {
        "model": "GLM-5.3", "temperature": 0.2, "seed": 20261029,
        "reasoning_effort": "low", "max_tokens": 8192, "sdk_max_retries": 0,
    },
    "seed_binding": "固定 seed=20261029（103983 核正：qad5_gen 执行入口常量 "
                    "QAD5_GEN_SEED=20261029，所有任务同值——不再按任务 id CRC32 派生；"
                    "原 crc32(task_id) 执行与对账记录〔97979/98141〕留档不改）",
    "protections": (
        "run_d5_gen 门控链（沿用）：①参考事实 span 逐字命中快照；②est_verify 冻结值与"
        "实际渲染精确匹配；③预算累计+前瞻（est+输出上限+5% 余量）触顶即停；"
        "④逐任务单次调用；⑤模型身份守卫（MISMATCH/UNCONFIRMED 持久化暂停）；"
        "⑥pause_state 未清除前拒绝再次执行"),
}
fm["corrections_103983"] = {
    "applied_at": now,
    "c1_authorization": "99836 授权引用限定在原 20 项 D2 SELF_GEN 任务；43 项模型处理授权"
                        "登记为待本批确认；逐篇来源许可与署名依据保留",
    "c2_params": "统一已验证 D5 配置并同步冻结清单与执行入口常量（固定 seed=20261029）",
    "c3_budget": "真实执行配置复算 + 20 tokens 差额核清 + 规划值/建议硬上限（见 budget_recomputed）",
    "s2_gate_note": "逐题保留所问维度、主体、条件、例外与证据对应关系（specs+prep_report）"
                    "——作为 S2 内检依据；语义质量交 S3 复核",
    "numbering_note": "执行时由统一登记根分配题号（既有 QAD5 占号 0001、0004..0023；"
                      "0002/0003 未见于交付存档，分配器复扫确认）",
}

# ---- ③ 预算核清（复算两种口径并核差）
tasks = plan["tasks"]
est_sum = sum(t["est_input_tokens"] for t in tasks)
out_sum = sum(t["max_output_tokens"] for t in tasks)
margin_task_sum = sum(t["margin_tokens"] for t in tasks)
margin_once = math.ceil(est_sum * 0.05)
per_task_total = sum(t["projected_tokens"] for t in tasks)
agg_total = est_sum + out_sum + margin_once
assert per_task_total == 537782 and agg_total == 537762 and margin_task_sum - margin_once == 20
fm["budget_recomputed"] = {
    "chars_per_token": 2.2,
    "cpt_basis": "生产预算配置 OPENKB_S2_LLM_CHARS_PER_TOKEN（.env 显式配置，"
                 "load_budget_config 读取）——与 QA-D1 103493 est_plan 生产口径及 103965 批"
                 "冻结/执行同一配置来源；模板渲染不受 seed/温度影响，est 复算值不变",
    "formula": "est=ceil(prompt_chars/2.2)；margin=ceil(est×5%)；projected=est+8192+margin（逐任务）",
    "recomputed": {"tasks": 43, "est_total": est_sum, "max_output_total": out_sum,
                   "margin_task_sum": margin_task_sum, "margin_total_once": margin_once,
                   "per_task_projected_sum": per_task_total, "agg_projected": agg_total},
    "delta_20_clarified": (
        f"537,782=逐任务 projected 求和（Σest {est_sum:,}+Σ输出上限 {out_sum:,}"
        f"+Σ逐任务余量 {margin_task_sum:,}）；537,762=总量公式（est_total+out_total+"
        f"ceil(Σest×5%)={margin_once:,}）。差额 20 tokens=43 项任务各自 5% 余量向上取整的"
        "累计进位（逐任务纯进位合计 20.40，总量口径仅一次进位 0.40）——两口径均正确，"
        "非计算错误"),
    "planning_value": per_task_total,
    "planning_basis": "执行前瞻（run_d5_gen）按逐任务累计判定触顶——规划值取逐任务求和口径 537,782",
    "suggested_hard_cap": per_task_total + 1,
    "hard_cap_basis": "沿用前瞻门『projected ≥ cap 即拦截』口径——cap=537,783 时恰允许"
                      "Σprojected=537,782 的完整批次",
}
(OUT / "frozen_manifest_103975.json").write_text(
    json.dumps(fm, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

# prep_report 授权表述同步核正
rep["materials"]["model_processing_authorization"] = (
    "待本批确认（103983 核正：99836 授权限定于原 20 项 D2 SELF_GEN 任务，不扩大引用至"
    "本批 D5 任务）；逐篇来源许可与署名依据保留（registry 逐篇登记）")
rep["corrections_103983"] = fm["corrections_103983"]
(OUT / "prep_report_103975.json").write_text(
    json.dumps(rep, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")

# ---- 重建交付 zip（同名更新：清单核正后原 103975 包以新 SHA 生效，主记录留旧→新 SHA）
stage = SCR / "deliver_103983"
if stage.exists():
    shutil.rmtree(stage)
stage.mkdir(parents=True)
readme = f"""# 103975 交付（103983 三处核正后同名更新）：QA-D5 43 项冻结清单

- 任务本体不动：43 题（北京 35/K8s 8）与逐题维度/主体/条件例外/证据对应关系原样保留
  （specs/prep_report），作为 S2 内检依据；语义质量交 S3 复核；执行时由统一登记根分配题号。
- ①授权核正：99836 授权引用限定在原 20 项 D2 SELF_GEN 任务；43 项模型处理授权登记为
  「待本批确认」；逐篇来源许可与署名依据保留（CC-BY-4.0 署名=source_url；北京
  Public Domain 出处可溯）。
- ②参数核正：GLM-5.3 / temperature 0.2 / seed 20261029（固定）/ low / max_tokens 8192 /
  SDK 重试 0——已同步冻结清单与 qad5_gen 执行入口常量（原 crc32(task_id) 口径留档 98141）。
- ③预算核清：Σest 176,672；逐任务 Σprojected=537,782（规划值，执行前瞻同口径）；
  总量公式口径 537,762；差额 20 tokens 为逐任务 5% 余量向上取整累计进位（两口径均正确）；
  建议硬上限 537,783（前瞻门 ≥ 拦截）。2.2 字符每 token——生产预算配置
  （与 103493/103965 同源）。
- 生成时间（UTC）：{now}；本轮零模型调用。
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
old_sha = hashlib.sha256(zpath.read_bytes()).hexdigest() if zpath.exists() else None
if zpath.exists():
    zpath.unlink()
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage).as_posix())
new_sha = hashlib.sha256(zpath.read_bytes()).hexdigest()
print(f"交付包同名更新：{zpath.name}")
print(f"  旧 SHA: {old_sha}")
print(f"  新 SHA: {new_sha} | {zpath.stat().st_size} bytes")

# ---- 解压复验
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
    f2 = json.loads((td / "frozen_manifest_103975.json").read_text(encoding="utf-8"))
    cond = (
        f2["ready"] == 43
        and all("待本批确认" in t["authorization_basis"][1] and "99836 授权限定" in t["authorization_basis"][1]
                for t in f2["tasks"])
        and f2["model_and_protection"]["request_params_binding"]["seed"] == 20261029
        and f2["budget_recomputed"]["planning_value"] == 537782
        and f2["budget_recomputed"]["suggested_hard_cap"] == 537783
        and "差额 20" in f2["budget_recomputed"]["delta_20_clarified"]
        and "crc32" in f2["model_and_protection"]["seed_binding"]
        and f2["corrections_103983"]["c1_authorization"]
    )
    (ok if cond else fail).append("三处核正落位（授权限定/固定 seed 绑定/差额核清+规划值+硬上限）")
    # specs 未动核对（与受控根一致）
    a = hashlib.sha256((td / "specs_d5_103975.jsonl").read_bytes()).hexdigest()
    b = hashlib.sha256((OUT / "specs_d5_103975.jsonl").read_bytes()).hexdigest()
    (ok if a == b else fail).append("specs 原样未动（与受控根逐字节一致）")
    hits = []
    for p in td.rglob("*"):
        if p.is_file():
            t = p.read_text(encoding="utf-8", errors="ignore")
            for pat in ("glpat-", "ai_user:", "password="):
                if pat in t:
                    hits.append(f"{p.name}:{pat}")
            import re as _re
            if _re.search(r"(?<!chars_per_)token=", t):
                hits.append(f"{p.name}:token=")
    (ok if not hits else fail).append("凭据扫描零命中" if not hits else f"凭据命中 {hits[:3]}")
print(f"复验：通过 {len(ok)} / 失败 {len(fail)}")
for o in ok:
    print("  ✓", o)
for f in fail:
    print("  ✗", f)
raise SystemExit(0 if not fail else 1)
