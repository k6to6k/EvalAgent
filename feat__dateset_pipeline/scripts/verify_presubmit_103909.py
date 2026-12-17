# -*- coding: utf-8 -*-
"""103909：15 题验证实际检查入口（零模型调用）。

对 S3 离线复核点名的 15 题：逐题记录旧版（r1）触发了哪项检查、修订版（r2）
如何处理；阴性对照（未点名 3 题）须 PASS（正确概括与合法短引文不误拦）。

输入：
- --v2b-zips：d1_103695_subbatch_v2_{1,2,3}.zip 所在目录（r1 数据源）
- --r2-dir：r2_units 目录（103905 修订包解包后）
输出：--out 指定 JSON（默认 presubmit_validation_103909.json）
"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from openkb_eval.datasets.builder.s2_generate.presubmit_review import review_case  # noqa: E402

TARGETS = ["QAD1-0135", "QAD1-0138", "QAD1-0143", "QAD1-0147", "QAD1-0153", "QAD1-0156",
           "QAD1-0157", "QAD1-0160", "QAD1-0164", "QAD1-0165", "QAD1-0166", "QAD1-0173",
           "QAD1-0175", "QAD1-0185", "QAD1-0189"]
NEGATIVES = ["QAD1-0122", "QAD1-0150", "QAD1-0180"]
S3_CODES = {
    "QAD1-0135": "QUESTION_CONTEXT_MISSING_PRODUCT",
    "QAD1-0138": "ANSWER_SCOPE_INCOMPLETE",
    "QAD1-0143": "EXHAUSTIVE_LIST_COLLAPSED",
    "QAD1-0147": "EVIDENCE_COVERAGE_INCOMPLETE",
    "QAD1-0153": "QUESTION_CONTEXT_MISSING_PRODUCT",
    "QAD1-0156": "QUESTION_CONTEXT_MISSING_PRODUCT",
    "QAD1-0157": "ANSWER_SCOPE_INCOMPLETE",
    "QAD1-0160": "QUESTION_CONTEXT_MISSING_PRODUCT",
    "QAD1-0164": "QUESTION_WORDING_AMBIGUOUS",
    "QAD1-0165": "SOURCE_OR_EXPORT_TOKEN_LOSS",
    "QAD1-0166": "UNSTATED_LIMIT_NOT_EXPLICIT",
    "QAD1-0173": "BOUNDARY_OVERLAP",
    "QAD1-0175": "QUESTION_CONTEXT_MISSING_PRODUCT",
    "QAD1-0185": "SOURCE_WORDING_AMBIGUOUS",
    "QAD1-0189": "SOURCE_RATIO_ANOMALY",
}


def _load_r1(zip_dir: Path) -> dict[str, dict]:
    wanted = set(TARGETS) | set(NEGATIVES)
    found: dict[str, dict] = {}
    for i in (1, 2, 3):
        with zipfile.ZipFile(zip_dir / f"d1_103695_subbatch_v2_{i}.zip") as zf:
            for member in [n for n in zf.namelist() if n.endswith("/candidates.jsonl")]:
                run = member.split("/")[1]
                for line in zf.read(member).decode("utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    cid = row.get("case_id") or (row.get("case") or {}).get("case_id")
                    if cid in wanted:
                        facts = json.loads(
                            zf.read(f"runs/{run}/verification_facts.json").decode("utf-8"))
                        found[cid] = {"case": row["case"], "facts": facts[cid], "run": run}
    return found


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="103909 15 题检查入口验证（零调用）")
    ap.add_argument("--v2b-zips", type=Path, required=True)
    ap.add_argument("--r2-dir", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("presubmit_validation_103909.json"))
    args = ap.parse_args(argv)

    r1 = _load_r1(args.v2b_zips)
    assert set(r1) >= set(TARGETS), f"r1 缺题：{set(TARGETS) - set(r1)}"
    rows = []
    for cid in TARGETS:
        rec = r1[cid]
        old = review_case(case_id=cid, question=rec["case"]["question"],
                          paraphrases=rec["case"].get("paraphrases"),
                          facts=rec["facts"], gold_spans=rec["case"]["gold_spans"])
        old_codes = sorted({f.code for f in old.findings})
        expected = S3_CODES[cid]
        hit = expected in old_codes
        r2_path = args.r2_dir / f"{cid}.json"
        if r2_path.exists():
            u = json.loads(r2_path.read_text(encoding="utf-8"))
            new = review_case(case_id=cid, question=u["question"],
                              paraphrases=u["paraphrases"],
                              facts=u["verification_facts"],
                              gold_spans=u["gold_spans"])
            new_disp, new_codes = new.disposition, sorted({f.code for f in new.findings})
        else:
            # 0173：保留 r1 单列未决（权威原件无法消除边界歧义）
            new_disp, new_codes = "R1_KEPT_OPEN", ["BOUNDARY_OVERLAP(PENDING_SOURCE_CONFIRM)"]
        rows.append({
            "case_id": cid, "s3_code": expected,
            "old_triggered": old_codes, "old_disposition": old.disposition,
            "old_hits_s3_finding": hit,
            "new_disposition": new_disp, "new_codes": new_codes,
            "r1_run": rec["run"],
        })
    neg = []
    for cid in NEGATIVES:
        rec = r1[cid]
        rv = review_case(case_id=cid, question=rec["case"]["question"],
                         paraphrases=rec["case"].get("paraphrases"),
                         facts=rec["facts"], gold_spans=rec["case"]["gold_spans"])
        neg.append({"case_id": cid, "disposition": rv.disposition,
                    "codes": sorted({f.code for f in rv.findings})})

    out = {
        "schema_version": "qad1-103909-presubmit-validation/1",
        "demand": 103909,
        "rule_source": "presubmit_review（src/openkb_eval/.../s2_generate/presubmit_review.py）",
        "summary": {
            "targeted": len(rows),
            "old_hit_s3_finding": sum(1 for r in rows if r["old_hits_s3_finding"]),
            "new_pass": sum(1 for r in rows if r["new_disposition"] == "PASS"),
            "new_s2_review": sum(1 for r in rows if r["new_disposition"] == "S2_REVIEW"),
            "new_r1_kept_open": sum(1 for r in rows if r["new_disposition"] == "R1_KEPT_OPEN"),
            "negatives_pass": sum(1 for n in neg if n["disposition"] == "PASS"),
        },
        "note": "S2_REVIEW 保留题=0185（原文语序歧义待条款侧确认）/0189（比例可疑待来源核实）/"
                "0173 保留 r1 待来源确认边界口径——均按'人工处理后再送审'不硬拦；"
                "阴性对照 3 题全 PASS 验证正确概括与合法短引文不误拦。",
        "cases": rows,
        "negatives": neg,
    }
    args.out.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8", newline="\n")
    print(json.dumps(out["summary"], ensure_ascii=False))
    print("out:", args.out)
    ok = out["summary"]["old_hit_s3_finding"] == 15 and out["summary"]["negatives_pass"] == 3
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
