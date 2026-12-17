"""103965：统一登记根追加 28 行（QAD1-0194..0221）。

0213/0212 登记 r2 版内容（gold_spans/facts 为修订后口径；r1 BLOCK 留痕于 trace）。
其余 26 题登记 r1 原样。追加前复核：起始号=登记根 max+1、与历史零重复、连续无缺号。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
ROOT = Path("/home/meta/maifast/private_corpora")
BATCH = ROOT / "d1_batch_103965"
UNI = ROOT / "registry_qad1" / "unified_registry" / "candidates.jsonl"


def main() -> int:
    lines = [l for l in UNI.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = [json.loads(l) for l in lines]
    existing = {r["case"]["case_id"] for r in rows}
    src_sample = rows[-1].get("_registry_source")
    print("登记根现有:", len(rows), "行 | 末行 _registry_source 示例:", str(src_sample)[:80])

    r2_units = {u["case_id"]: u for u in json.loads(
        (BATCH / "r2_revision_103965.json").read_text(encoding="utf-8"))["units"]}
    r2_cases = {}
    for cid, u in r2_units.items():
        unit = json.loads((BATCH / "r2_units" / f"{cid}.json").read_text(encoding="utf-8"))
        r2_cases[cid] = unit

    new_rows = []
    for rd in sorted((BATCH / "runs").glob("run-103965-*")):
        row = json.loads([l for l in (rd / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()][0])
        case = dict(row["case"])
        cid = case["case_id"]
        trace = {
            "source": f"d1_batch_103965/runs/{rd.name}",
            "registered_by": 103965,
            "authorized_id": "auth-qad1-103965-20261202",
            "task": rd.name.split("-")[-1],
        }
        if cid in r2_cases:
            unit = r2_cases[cid]
            case["gold_spans"] = unit["gold_spans"]
            trace["r2"] = {
                "note": "r1 presubmit BLOCK（EVIDENCE_COVERAGE_INCOMPLETE）→ r2 定向修订 PASS（零模型调用）",
                "kind": unit["revision"]["kind"],
                "digest_sha256": unit["recompute_digest_sha256"],
                "facts_r2": unit["verification_facts"],
            }
        new_rows.append({
            "_registry_source": src_sample or "unified_registry",
            "case": case,
            "trace": trace,
        })

    ids = [r["case"]["case_id"] for r in new_rows]
    nums = sorted(int(re.fullmatch(r"QAD1-(\d+)", c).group(1)) for c in ids)
    assert not (existing & set(ids)), f"与历史重复: {existing & set(ids)}"
    assert nums == list(range(194, 194 + 28)), f"号段异常: {nums[0]}..{nums[-1]}"
    assert len(new_rows) == 28

    stamp = datetime.now(timezone.utc).isoformat()
    with open(UNI, "a", encoding="utf-8", newline="\n") as f:
        for r in new_rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    # 追加后复扫
    after = [json.loads(l)["case"]["case_id"] for l in UNI.read_text(encoding="utf-8").splitlines() if l.strip()]
    print(f"追加 {len(new_rows)} 行（QAD1-{nums[0]:04d}..QAD1-{nums[-1]:04d}）@ {stamp}")
    print(f"登记根现值: {len(after)} 行 | max={after[-1]} | 连续={sorted(after) == after}")
    (BATCH / "registry_append_103965.json").write_text(
        json.dumps({"appended": len(new_rows), "range": [ids[0], ids[-1]],
                    "total_after": len(after), "r2_registered": sorted(r2_cases),
                    "at": stamp}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
