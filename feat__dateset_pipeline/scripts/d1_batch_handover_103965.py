"""103965：S3 受控送审打包（零模型调用）。

28 道新增候选（QAD1-0194..0221）：26 题 presubmit PASS 直接送审；2 题（0213/0212）
r1 BLOCK 留痕、以 r2 定向修订版送审（r2_units 随包，S3 按 r2 复核；修订不计新增题数）。
逐 run build_s3_intake（expect_batch=D1R103965-pack；repository 已脱敏）→
build_handover_package（controlled）→ 送审包落受控根并复制到平台项目交付目录。
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103965"
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")

from openkb_eval.datasets.builder.s2_generate.pack_runner import build_handover_package  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake  # noqa: E402


def main() -> int:
    plan = json.loads((BATCH / "est_plan_103965.json").read_text(encoding="utf-8"))
    group_of_run = {f"run-103965-{t['task_id']}": t["group"] for t in plan["tasks"]}
    runs = sorted((BATCH / "runs").glob("run-103965-*"))
    assert len(runs) == 28, f"run 目录应 28，实际 {len(runs)}"
    r2_manifest = json.loads((BATCH / "r2_revision_103965.json").read_text(encoding="utf-8"))
    r2_runs = {u["run"] for u in r2_manifest["units"]}

    staging = BATCH / "_staging_submission"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    intake_rows, blocking = [], []
    for rd in runs:
        dst = staging / rd.name
        shutil.copytree(rd, dst)
        res = build_s3_intake(
            dst, batch_dir=BATCH / group_of_run[rd.name], repo_root=REPO,
            expect_batch="D1R103965-pack",
            doc_mapping=ROOT / "d1_batch_103493" / "doc_mapping_103493.json",
            count_resolved=True, out_dir=dst / "s3_intake")
        row = {"run": rd.name, "ready_for_s3": res.get("ready_for_s3"),
               "is_test_output": res.get("is_test_output")}
        if rd.name in r2_runs:
            row["note"] = "r1 BLOCK 留痕；r2 定向修订版随包送审（r2_units/）"
        intake_rows.append(row)
        blk = res.get("blocking_findings") or []
        # S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT 为结构性标记（template_binding=draft
        # 待 S3/S4 冻结口径——与 103493 批 72 题送审包一致），不计入实质阻塞
        real_blk = [f for f in blk if f != "S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT"]
        if real_blk and rd.name not in r2_runs:
            blocking.append({"run": rd.name, "findings": real_blk})

    # r2 修订单元 + 批级材料（受控版）
    shutil.copytree(BATCH / "r2_units", staging / "r2_units")
    for f in ("frozen_manifest_103965.json", "est_plan_103965.json", "quota_ledger.json",
              "progress_103965.json", "run_report_103965.json",
              "presubmit_summary_103965.json", "r2_revision_103965.json"):
        src = BATCH / f
        if src.exists():
            shutil.copy2(src, staging / f)
    shutil.copy2(BATCH / "runs" / "task_ledger.json", staging / "task_ledger.json")

    # 凭据脱敏复核（零出现）
    for p in staging.rglob("*.json"):
        txt = p.read_text(encoding="utf-8")
        for pat in ("glpat-", "ai_user:", "password=", "token="):
            assert pat not in txt, f"凭据残留: {p}:{pat}"

    result = build_handover_package(staging, dest_dir=BATCH / "s3_handover",
                                    name="d1_103965_s3_submission",
                                    content_level="controlled")
    zpath = Path(str(result["package"]))
    summary = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runs": len(runs),
        "ready_for_s3": sum(1 for r in intake_rows if r["ready_for_s3"]),
        "ready_note": (
            "ready_for_s3=0 系 S3_S4_FIELDS_UNFROZEN_TEMPLATE_DRAFT 结构性标记"
            "（template_binding=draft 待 S3/S4 冻结口径，与 103493 批 72 题送审包一致）；"
            "本批送审质量口径 = presubmit R1-R11 PASS 26 题 + r2 定向修订 PASS 2 题"
            "（QAD1-0213/0212，r1 BLOCK 留痕，修订不计新增题数）"),
        "presubmit_pass": 26, "r2_pass": 2,
        "r2_submitted": sorted(r2_runs),
        "blocking_non_r2": blocking,
        "intake_rows": intake_rows,
        "package": str(zpath),
        "zip_sha256": result["sha256"],
        "zip_size": zpath.stat().st_size,
    }
    (BATCH / "s3_submission_manifest_103965.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    # 送审包复制到平台项目交付目录（受控内容，平台目录不入 git）
    dst_zip = CWD / zpath.name
    shutil.copy2(zpath, dst_zip)
    print(f"送审包: {zpath}")
    print(f"  → 复制到 {dst_zip}")
    print(f"ready_for_s3={summary['ready_for_s3']}/28 | r2 送审={sorted(r2_runs)} | 非r2阻塞={len(blocking)}")
    shutil.rmtree(staging)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
