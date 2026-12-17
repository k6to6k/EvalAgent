"""103493：S3 送审打包（零模型调用）——72 题分 3 个不重叠子批（25+25+22）。

每子批：复制该批 run 目录到 staging → 逐 run build_s3_intake（expect_batch
=D1R103493-pack；repository 已脱敏）→ build_handover_package（controlled）
→ 附批级授权/账本/进度材料。不逐题打包；送审包落受控根（私有原文不进 git）。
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
BATCH = ROOT / "d1_batch_103493"
DEST = BATCH / "s3_handover"

from openkb_eval.datasets.builder.s2_generate.pack_runner import build_handover_package  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.s3_intake import build_s3_intake  # noqa: E402


def main() -> int:
    # 72 题按 case_id 升序 → 3 子批
    rows = []
    for rd in sorted((BATCH / "runs").glob("run-103493-*")):
        f = rd / "candidates.jsonl"
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                rows.append((r["case"]["case_id"], rd.name))
    rows.sort()
    assert len(rows) == 72, f"72 题核对失败: {len(rows)}"
    groups = [rows[:25], rows[25:50], rows[50:]]
    assert all(len(g) > 0 for g in groups) and sum(len(g) for g in groups) == 72

    # 各任务 seed 所在输入组（intake 的 batch_dir 对照语料）
    seed_group = {}
    for t in json.loads((BATCH / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]:
        seed_group[t["task_id"]] = t["seed_id"]
    grp_of_seed = {}
    for g in sorted(BATCH.glob("input_g*")):
        for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                grp_of_seed[json.loads(line)["seed_id"]] = g

    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "sub_batches": []}
    for bi, grp in enumerate(groups, start=1):
        name = f"d1_103493_subbatch_{bi}"
        staging = BATCH / f"_staging_sub{bi}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        intake_results, blocking = [], []
        for case_id, rd_name in grp:
            tid = rd_name.split("-")[-1]
            src_run = BATCH / "runs" / rd_name
            dst_run = staging / rd_name
            shutil.copytree(src_run, dst_run)
            batch_dir = grp_of_seed[seed_group[tid]]
            res = build_s3_intake(dst_run, batch_dir=batch_dir, repo_root=REPO,
                                  expect_batch="D1R103493-pack",
                                  doc_mapping=BATCH / "doc_mapping_103493.json",
                                  count_resolved=True,  # r1 冻结书面口径（93280/93294/93621，同语料适用）
                                  out_dir=dst_run / "s3_intake")
            intake_results.append({"case_id": case_id, "run": rd_name,
                                   "ready_for_s3": res.get("ready_for_s3"),
                                   "is_test_output": res.get("is_test_output")})
            blk = res.get("blocking_findings") or []
            if blk:
                blocking.append({"case_id": case_id, "findings": blk})
        # 批级授权/账本/进度材料（受控版）
        for f in ("frozen_manifest_103493.json", "est_plan_103493.json", "quota_ledger.json",
                  "progress_103493.json", "run_report_103493.json"):
            src = BATCH / f
            if src.exists():
                shutil.copy2(src, staging / f)
        shutil.copy2(BATCH / "runs" / "task_ledger.json", staging / "task_ledger.json")
        # repository 脱敏复核（凭据零出现）
        for p in staging.rglob("*.json"):
            txt = p.read_text(encoding="utf-8")
            assert "glpat-" not in txt and "ai_user:" not in txt, f"凭据残留: {p}"
        zpath = build_handover_package(staging, dest_dir=DEST, name=name, content_level="controlled")
        manifest["sub_batches"].append({
            "name": name, "cases": [c for c, _ in grp], "count": len(grp),
            "case_range": f"{grp[0][0]}..{grp[-1][0]}",
            "ready_for_s3": sum(1 for x in intake_results if x["ready_for_s3"]),
            "blocking": blocking,
        })
        print(f"[sub{bi}] {len(grp)} 题（{grp[0][0]}..{grp[-1][0]}） ready={manifest['sub_batches'][-1]['ready_for_s3']} "
              f"blocking={len(blocking)} → {zpath}")
        shutil.rmtree(staging)

    (BATCH / "s3_handover_manifest_103493.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("子批清单:", BATCH / "s3_handover_manifest_103493.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
