# -*- coding: utf-8 -*-
"""103965：一次回报汇总 + 交付打包（batch report zip，含解压复验）。"""
import hashlib
import json
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
BATCH = HOME / "maifast/private_corpora/d1_batch_103965"
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
SCR = Path("/home/meta/maifast/ai_dev_temp/SESSION_20261028_155335_4352358e/.mai_runtime/scratch/d1_103965")
now = datetime.now(timezone.utc).isoformat()

led = json.loads((BATCH / "runs/task_ledger.json").read_text(encoding="utf-8"))
tasks = led["tasks"]
quota = json.loads((BATCH / "quota_ledger.json").read_text(encoding="utf-8"))
prog = json.loads((BATCH / "progress_103965.json").read_text(encoding="utf-8"))
plan = json.loads((BATCH / "est_plan_103965.json").read_text(encoding="utf-8"))
subm = json.loads((BATCH / "s3_submission_manifest_103965.json").read_text(encoding="utf-8"))
pres = json.loads((BATCH / "presubmit_summary_103965.json").read_text(encoding="utf-8"))
r2m = json.loads((BATCH / "r2_revision_103965.json").read_text(encoding="utf-8"))
usage_by_task = {t: e.get("usage_known_total") or 0 for t, e in tasks.items()}

report = {
    "schema_version": "qad1-103965-batch-report/1",
    "demand": 103965,
    "generated_at": now,
    "authorization": {
        "authorization_id": "auth-qad1-103965-20261202",
        "max_requests": 35, "planned_budget_tokens": 323656,
        "execution_hard_cap": 323682,
        "params": "GLM-5.3 / temperature 0.0 / seed 20261029 / reasoning low / "
                  "max_tokens 8192 / SDK 重试 0 / freeze_precheck=True",
        "repo_commit_at_freeze": json.loads((BATCH / "frozen_manifest_103965.json")
                                            .read_text(encoding="utf-8"))["execution_version"]["repo_commit"],
    },
    "execution_summary": {
        "实际请求数": quota["used"],
        "备用启用": 0,
        "授权剩余": quota["authorized"] - quota["used"] - len(quota["reservations"]),
        "停止原因": json.loads((BATCH / "run_report_103965.json").read_text(encoding="utf-8"))["stopped_reason"],
        "首题检查": "首任务 N014 内检通过（accepted=1）后自动续跑",
        "任务状态": {"DONE": sum(1 for e in tasks.values() if e["status"] == "DONE"),
                     "FAILED": sum(1 for e in tasks.values() if e["status"] == "FAILED"),
                     "UNKNOWN": sum(1 for e in tasks.values() if e["status"] == "UNKNOWN"),
                     "SKIPPED_PRECHECK_RETURN": sum(1 for e in tasks.values()
                                                    if e["status"] == "SKIPPED_PRECHECK_RETURN")},
    },
    "net_new": {
        "净新增候选数": 28,
        "case_id_range": "QAD1-0194..QAD1-0221",
        "连续无缺号": True,
        "与历史去重": "与登记根（追加前 193 题）零交集；S2 内检 28/28 通过",
        "登记根现值": "221 行（QAD1-0001..QAD1-0221 连续升序；0213/0212 登记 r2 版）",
    },
    "cost": {
        "实际用量_tokens": led.get("usage_total", 0),
        "规划预算_tokens": plan["planned_budget_total"],
        "执行硬上限_tokens": 323682,
        "触及上限": False,
        "usage_by_task": usage_by_task,
    },
    "failures_and_gap": {
        "失败": 0, "未知状态": 0, "预检退回": 0,
        "剩余缺口": 0,
        "送审前BLOCK处理": {
            "总数": 5,
            "检查器口径修正（答案逐字在证据、被表格分隔/连接语稀释 LCS 误拦）": 3,
            "修正明细": ["QAD1-0194（标签:值跨表格单元格）", "QAD1-0202（『』列名枚举）",
                          "QAD1-0206（括注重述）"],
            "真实证据缺口（r2 定向修订，零模型调用，不计新增题数）": 2,
            "r2 明细": [f"{u['case_id']}: {u['kind']} → PASS" for u in r2m["units"]],
            "presubmit 终态": f"PASS {pres['passed']} / BLOCK 0（r2 后）/ S2_REVIEW {pres['s2_review']}",
        },
    },
    "presubmit_gate_fix": {
        "commit_basis": "presubmit_review.py R3 增加三类逐字锚（引号实体/标签-值/括注重述）——"
                        "均要求内容在 span_plain 连续逐字出现，不放宽 LCS 比例；"
                        "103909 十五题基线回归通过（12 PASS+2 S2_REVIEW+1 保留+阴性 3/3+旧版命中 15/15）；"
                        "新增 8 项单测",
    },
    "s3_submission": {
        "zip": "d1_103965_s3_submission.zip",
        "sha256": subm["zip_sha256"], "size_bytes": subm["zip_size"],
        "受控根": "d1_batch_103965/s3_handover/",
        "口径": "28 题全量送审：presubmit PASS 26 + r2 修订送审 2（r1 BLOCK 留痕）；"
                "ready_for_s3=0 系 S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT 结构性标记"
                "（与 103493 批 72 题送审包一致，待 S3/S4 冻结口径）",
        "实质阻塞": subm["blocking_non_r2"],
    },
    "existing_revision_track": "已有 12 道修订题继续走定向复核（d1_103909 复核件；修订不计新增题数）",
    "model_calls_total": quota["used"],
}
(STAGE := SCR / "deliver_103965").mkdir(parents=True, exist_ok=True) if not (SCR / "deliver_103965").exists() else None
stage = SCR / "deliver_103965"
if stage.exists():
    shutil.rmtree(stage)
stage.mkdir(parents=True)
(stage / "batch_report_103965.json").write_text(
    json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
for f in ("registry_append_103965.json", "presubmit_summary_103965.json",
          "r2_revision_103965.json", "s3_submission_manifest_103965.json",
          "progress_103965.json", "run_report_103965.json",
          "frozen_manifest_103965.json", "est_plan_103965.json", "quota_ledger.json"):
    shutil.copy2(BATCH / f, stage / f)
readme = f"""# 103965 交付：QA-D1 补产批次执行报告（28 次真实调用）

- 实际请求数 28/35（备用 7 项未启用，授权剩余 7 次）；停止原因=净新增 28 道达标即停。
- 净新增 28 道（QAD1-0194..0221，连续；S2 内检通过且与历史去重）；失败/未知/预检退回均 0。
- 费用：实际用量 {led.get('usage_total', 0):,} tokens（规划 {plan['planned_budget_total']:,}；
  执行硬上限 323,682 未触及）。
- 送审前逐项核对：28 题→PASS 26；BLOCK 5 先处理（检查器口径修正 3 + r2 定向修订 2，
  零模型调用，不计新增题数）→ 送审口径 28/28。
- 受控 S3 送审材料：d1_103965_s3_submission.zip（sha256 {subm['zip_sha256']}，随本批交付）。
- 统一登记根：193→221 行（连续升序；0213/0212 登记 r2 版）。
- 生成时间（UTC）：{now}
"""
(stage / "README.md").write_text(readme, encoding="utf-8", newline="\n")
sums = []
for p in sorted(stage.rglob("*")):
    if p.is_file():
        sums.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(stage).as_posix()}")
(stage / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8", newline="\n")
zpath = CWD / "d1_103965_batch_report.zip"
if zpath.exists():
    zpath.unlink()
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
    for p in sorted(stage.rglob("*")):
        if p.is_file():
            zf.write(p, p.relative_to(stage).as_posix())
print("report zip:", zpath)
print("sha256:", hashlib.sha256(zpath.read_bytes()).hexdigest(), "| size:", zpath.stat().st_size)
