"""103965：送审前逐项核对（presubmit R1-R11，零模型调用）+ 汇总。

28 道 新增候选逐题核对题面/答案要点/证据（103909 presubmit_review 入口）；
BLOCK/S2_REVIEW 逐项登记——BLOCK 先处理（不送审），S2_REVIEW 单列待核。
明细落 presubmit_review.jsonl（各 run 目录），汇总落受控根批目录。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
BATCH = Path("/home/meta/maifast/private_corpora/d1_batch_103965")

from openkb_eval.datasets.builder.s2_generate.presubmit_review import review_run_dir  # noqa: E402


def main() -> int:
    runs = sorted((BATCH / "runs").glob("run-103965-*"))
    assert len(runs) == 28, f"run 目录应 28，实际 {len(runs)}"
    summary = {"reviewed": 0, "blocked": 0, "s2_review": 0, "passed": 0,
               "block_cases": [], "s2_review_cases": [], "per_run": []}
    for rd in runs:
        res = review_run_dir(rd)
        summary["reviewed"] += res["reviewed"]
        summary["blocked"] += res["blocked"]
        summary["s2_review"] += res["s2_review"]
        summary["passed"] += res["passed"]
        for rec in res["records"]:
            if rec["disposition"] == "BLOCK":
                summary["block_cases"].append({
                    "case_id": rec["case_id"], "run": rd.name,
                    "findings": rec["findings"]})
            elif rec["disposition"] == "S2_REVIEW":
                summary["s2_review_cases"].append({
                    "case_id": rec["case_id"], "run": rd.name,
                    "findings": rec["findings"]})
        summary["per_run"].append({"run": rd.name, "reviewed": res["reviewed"],
                                   "passed": res["passed"], "blocked": res["blocked"],
                                   "s2_review": res["s2_review"]})
    (BATCH / "presubmit_summary_103965.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"核对 {summary['reviewed']} 题：PASS={summary['passed']} "
          f"BLOCK={summary['blocked']} S2_REVIEW={summary['s2_review']}")
    for b in summary["block_cases"]:
        print("  [BLOCK]", b["case_id"], [f["code"] for f in b["findings"]])
    for s in summary["s2_review_cases"]:
        print("  [S2_REVIEW]", s["case_id"], [f["code"] for f in s["findings"]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
