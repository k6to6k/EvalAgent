"""103695：S3 送审包按新号重建（零调用）——72 题 0122..0193 分 3 不重叠子批。

- staging 复制 run 目录后按旧新映射替换全部文本文件中的 case_id（原始 runs/ 不动）
- 附包：旧新映射/doc 映射 v2/授权审计/旧包状态/登记根清单
- 逐 run build_s3_intake（doc_mapping v2 + count_resolved）→ build_handover_package
- 凭据脱敏复核（glpat-/ai_user: 零出现）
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

mp = json.loads((BATCH / "case_id_renumber_map_103695.json").read_text(encoding="utf-8"))
OLD2NEW = {m["old_case_id"]: m["new_case_id"] for m in mp["mapping"]}
# 新号按升序分 3 子批（25+25+22）——与旧包切分同构（保序映射）
pairs = sorted(OLD2NEW.items(), key=lambda kv: int(kv[1][-4:]))
groups = [pairs[:25], pairs[25:50], pairs[50:]]
assert sum(len(g) for g in groups) == 72

seed_group = {t["task_id"]: t["seed_id"] for t in json.loads((BATCH / "est_plan_103493.json").read_text(encoding="utf-8"))["tasks"]}
grp_of_seed = {}
for g in sorted(BATCH.glob("input_g*")):
    for line in (g / "seed_queue.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            grp_of_seed[json.loads(line)["seed_id"]] = g

def apply_map_text(text: str) -> str:
    for old, new in OLD2NEW.items():
        text = text.replace(old, new)
    return text

manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "renumber_demand": 103695, "sub_batches": []}
for bi, grp in enumerate(groups, start=1):
    name = f"d1_103695_subbatch_v2_{bi}"
    staging = BATCH / f"_staging_v2_sub{bi}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    ready, blocking = 0, []
    for old_id, new_id in grp:
        run_dir_name = "run-103493-" + next(m["run_dir"].split("/")[-1].split("-")[-1] for m in mp["mapping"] if m["old_case_id"] == old_id)
        src_run = BATCH / "runs" / run_dir_name
        dst_run = staging / run_dir_name
        shutil.copytree(src_run, dst_run)
        # 全部文本文件 case_id 映射替换（仅 staging；原始记录不动）
        for p in dst_run.rglob("*"):
            if p.is_file() and p.suffix in {".json", ".jsonl", ".txt"}:
                p.write_text(apply_map_text(p.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
        tid = run_dir_name.split("-")[-1]
        batch_dir = grp_of_seed[seed_group[tid]]
        res = build_s3_intake(dst_run, batch_dir=batch_dir, repo_root=REPO,
                              expect_batch="D1R103493-pack",
                              doc_mapping=BATCH / "doc_mapping_103695_v2.json",
                              count_resolved=True,
                              out_dir=dst_run / "s3_intake")
        if res.get("ready_for_s3"):
            ready += 1
        blk = res.get("blocking_findings") or []
        if blk:
            blocking.append({"case_id": new_id, "findings": blk})
    # 批级材料
    for f in ("case_id_renumber_map_103695.json", "doc_mapping_103695_v2.json",
              "doc_authorization_audit_103695.json", "s3_package_status_103695.json",
              "frozen_manifest_103493.json", "est_plan_103493.json", "quota_ledger.json",
              "progress_103493.json", "run_report_103493.json"):
        src = BATCH / f
        if src.exists():
            shutil.copy2(src, staging / f)
    # 账本入包（controlled 打包器要求存在）：case_id 同步映射为新号视图；原始账本
    # 保留受控根 d1_batch_103493/runs/task_ledger.json 未改动——视图顶层注明核正关系。
    tl_txt = apply_map_text((BATCH / "runs/task_ledger.json").read_text(encoding="utf-8"))
    tl = json.loads(tl_txt)
    tl["renumber_note"] = ("编号核正视视图（103695）：执行时分配的旧 case_id 已按 "
                           "case_id_renumber_map_103695.json 映射为本包新号；原始账本未改动，"
                           "保留于受控根 d1_batch_103493/runs/task_ledger.json")
    (staging / "task_ledger.json").write_text(
        json.dumps(tl, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    # 凭据复核
    for p in staging.rglob("*.json"):
        txt = p.read_text(encoding="utf-8")
        assert "glpat-" not in txt and "ai_user:" not in txt, f"凭据残留: {p}"
    zpath = build_handover_package(staging, dest_dir=DEST, name=name, content_level="controlled")
    manifest["sub_batches"].append({
        "name": name, "old_case_range": f"{grp[0][0]}..{grp[-1][0]}",
        "new_case_range": f"{grp[0][1]}..{grp[-1][1]}", "count": len(grp),
        "ready_for_s3": ready, "blocking": blocking,
        "sha256": zpath.get("sha256") if isinstance(zpath, dict) else None,
        "zip": str(zpath.get("package") if isinstance(zpath, dict) else zpath)})
    print(f"[v2-sub{bi}] {len(grp)} 题 {grp[0][1]}..{grp[-1][1]} ready={ready} blocking={len(blocking)} → {zpath if not isinstance(zpath, dict) else zpath['sha256'][:16]}…")
    shutil.rmtree(staging)

(BATCH / "s3_handover_v2_manifest_103695.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
print("manifest:", BATCH / "s3_handover_v2_manifest_103695.json")
