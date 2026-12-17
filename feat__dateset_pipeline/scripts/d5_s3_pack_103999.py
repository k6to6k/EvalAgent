# -*- coding: utf-8 -*-
"""103999：统一登记根追加 + S3 集中交付打包 + 一次回报数据（零模型调用）。"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
PREP = Path.home() / "maifast/private_corpora/d5_prep_103975"
RUNS = PREP / "runs_103999"
REG = Path.home() / "maifast/private_corpora/registry_qad5/unified_registry/candidates.jsonl"
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
now = datetime.now(timezone.utc).isoformat()

import sys
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.qad5_gen import D5GenTaskSpec, snapshot_text  # noqa: E402

specs = {json.loads(l)["task_id"]: json.loads(l)
         for l in (PREP / "specs_d5_103975.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()}
rep = {t["task_id"]: t for t in json.loads((PREP / "prep_report_103975.json").read_text(encoding="utf-8"))["tasks"]}
quota = json.loads((PREP / "quota_ledger_103999.json").read_text(encoding="utf-8"))
runrep = json.loads((PREP / "run_report_103999.json").read_text(encoding="utf-8"))
verify = json.loads((PREP / "verify_103999.json").read_text(encoding="utf-8"))

# ---- ① 统一登记根追加（43 行；幂等）
have = set()
for l in REG.read_text(encoding="utf-8").splitlines():
    if l.strip():
        have.add(json.loads(l)["case"]["case_id"])
new_rows = []
index_rows = []
for rd in sorted(RUNS.glob("run-d5-103975-*")):
    for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines():
        if not l.strip():
            continue
        rec = json.loads(l)
        cid = rec["case"]["case_id"]
        tid = rec["trace"]["sample_id"]
        if cid not in have:
            new_rows.append({"_registry_source": f"d5_prep_103975/runs_103999/{rd.name}/candidates.jsonl",
                             "case": rec["case"], "trace": rec["trace"]})
        index_rows.append({
            "case_id": cid, "task_id": tid, "run": rd.name, "doc_id": specs[tid]["doc_id"],
            "title": rep[tid]["title"], "license": rep[tid]["license"],
            "domain": rep[tid]["domain"], "facets": rep[tid]["facets"],
            "question_head": rec["case"]["question"][:64],
            "key_facts": len(rec["case"]["key_facts"]),
            "evidence_bindings": len(rec["case"]["metadata"]["key_fact_evidence"]),
            "ambiguous_positions": sum(1 for e in rec["case"]["metadata"]["key_fact_evidence"]
                                       if e.get("position_ambiguous")),
            "context_snapshot_sha256": rec["case"]["metadata"]["context_snapshot_sha256"],
            "prompt_sha256": rec["case"]["metadata"]["prompt_sha256"],
            "template_version": rec["case"]["metadata"]["template_version"],
        })
assert len(new_rows) == 43 and len(index_rows) == 43
with open(REG, "a", encoding="utf-8", newline="\n") as f:
    for r in new_rows:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
ids = [json.loads(l)["case"]["case_id"] for l in REG.read_text(encoding="utf-8").splitlines() if l.strip()]
nums = sorted(int(x.split("-")[1]) for x in ids)
print(f"登记根追加 43 行：现 {len(ids)} 行；本批 QAD5-0024..0066；缺号 "
      f"{[n for n in range(1, 67) if n not in nums]}")

# ---- ② S3 集中交付包
stage = PREP / "_staging_s3_103999"
if stage.exists():
    shutil.rmtree(stage)
stage.mkdir(parents=True)
# 快照原文（逐 case 实际输入，可复算 span）
snap_dir = stage / "context_snapshots"
snap_dir.mkdir()
for row in index_rows:
    sp = specs[row["task_id"]]
    text = snapshot_text(D5GenTaskSpec(**{**sp, "est_input_tokens": sp.get("est_input_tokens") or 0}))
    p = snap_dir / f"{row['case_id']}.snapshot.txt"
    p.write_text(text, encoding="utf-8", newline="\n")
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == row["context_snapshot_sha256"]
run_root = stage / "runs"
run_root.mkdir()
for rd in sorted(RUNS.glob("run-d5-103975-*")):
    shutil.copytree(rd, run_root / rd.name)
report = {
    "schema_version": "qad5-103999-batch-report/1", "demand": 103999,
    "authorization_id": "auth-qad5-103999-20261202",
    "execution_commit": json.loads((PREP / "frozen_auth_103999.json").read_text(encoding="utf-8"))
                        ["execution_version"]["repo_commit"],
    "generated_at": now,
    "实际调用": quota["used"], "候选数量": 43, "补试": 0,
    "失败": {"FAILED": 0, "SKIPPED_PAUSED": 0, "块异常": 0},
    "用量": {"provider_calls_total_tokens": verify["usage_total_tokens"],
             "规划预算": 537782, "执行硬上限": 537783, "触及上限": False},
    "未知预留": len(quota["reservations"]),
    "题号段": "QAD5-0024..0066（连续；统一登记根扫描分配，历史占号 0001/0004..0023）",
    "四要素内检": "43/43 通过（维度/主体/条件例外/原文支持；span 逐字∈快照硬校验）",
    "语义质量": "交 S3 复核——候选保持 model_draft_pending_verification / left_to_S3 诊断待审状态",
    "门修正留痕": [
        "首题门「对比」判别词补「新增/各自/不同/差异/升级」（P035 以『新增功能（对比线上系统）』覆盖对比维度，原词表误拦——输出未重生成，零额外调用）",
        "批级内检「例外」补本体词、「条件」补「须/取值」（0053/0066 题面逐字含『例外』、0025 以『必须』表达条件——技术文档语形，非漏答）",
    ],
    "cases": index_rows,
}
(stage / "batch_report_103999.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
for f in ("frozen_auth_103999.json", "quota_ledger_103999.json",
          "run_report_103999.json", "verify_103999.json"):
    shutil.copy2(PREP / f, stage / f)
readme = f"""# 103999：QA-D5 43 项生成批次 S3 集中交付（QAD5-0024..0066）

- 实际调用 43/43（每项一次，补试 0）；候选 43；失败/未知预留 0；用量 {verify['usage_total_tokens']:,} tokens
  （规划 537,782 / 硬上限 537,783 未触及）。
- 每候选随附：实际原文快照（context_snapshots/{ '{case_id}' }.snapshot.txt，sha 与登记一致）、
  逐条证据绑定（metadata.key_fact_evidence：span/chunk/偏移/多命中歧义标注）、版本
  （template s2-qad5-gen/0.2.0-draft；execution_commit 见 batch_report）、可复算摘要
  （delivery_digests + verify_103999 指纹自检）。
- 诊断待审状态保留：is_test_output=true / gold_answer_status=model_draft_pending_verification /
  semantic_check=left_to_S3——语义质量交 S3 复核。
- 请求参数：GLM-5.3 / temperature 0.2 / 固定 seed 20261029 / low / max_tokens 8192 / SDK 重试 0
  （frozen_auth_103999 指纹白名单 + quota 账本 43 次；身份回显 glm-5.3 全对）。
- 生成时间（UTC）：{now}
"""
(stage / "README.md").write_text(readme, encoding="utf-8", newline="\n")
sums = []
for p in sorted(stage.rglob("*")):
    if p.is_file():
        sums.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage).as_posix()}")
(stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
zpath = CWD / "d5_103999_s3_submission.zip"
if zpath.exists():
    zpath.unlink()
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage).as_posix())
print(f"S3 交付包: {zpath}")
print("sha256:", hashlib.sha256(zpath.read_bytes()).hexdigest(), "| size:", zpath.stat().st_size)
shutil.rmtree(stage)
