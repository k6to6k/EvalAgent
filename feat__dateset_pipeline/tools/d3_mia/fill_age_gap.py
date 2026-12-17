"""把真值里已可算的时间差回填进题目文件的 pair_audit，供 S4 直接核对。

## 问题

严格B 的题目文件里 `pair_audit.age_gap_days` 只有 1 条有值，其余全为 null、`age_rule=skip_unknown`；
但真值 `sec_d3_truth_203.json` 里已有 42 对可算（39 条回填日期 + 1 条纠错 + 1 条配对自带）。
S4 拿到的实包因此看不出"到底哪些对有时间差"。

## 做法

只读真值，把可算的 `age_gap_days` / `date_source` 写回 `pair_audit`，并补 `age_gap_caliber` 说明来源；
`age_rule` 同步改为 `computed`，不覆盖原有 `within_90d` 这类更具体的标注。不改探针、不改 doc_in/doc_out。

## 用法

    python tools/d3_mia/fill_age_gap.py --cases <81.json> --truth <truth.json> --out <out.json>
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def fill(cases: dict, truth: dict, tier: str = "strictB") -> tuple[dict, dict]:
    truth_rows = {r["doc_in"]: r for r in truth["tiers"][tier]}
    filled, missing = 0, 0
    out = json.loads(json.dumps(cases))
    for case in out["cases"]:
        row = truth_rows.get(case["doc_in"])
        if row is None:
            missing += 1
            continue
        gap = row.get("age_gap_days")
        audit = case.setdefault("pair_audit", {})
        if isinstance(gap, (int, float)):
            audit["age_gap_days"] = int(gap)
            audit["age_gap_caliber"] = row.get("date_source") or "pair_age_gap"
            if audit.get("age_rule") in (None, "", "skip_unknown"):
                audit["age_rule"] = "computed"
            filled += 1
        else:
            audit["age_gap_days"] = None
            audit.setdefault("age_rule", "skip_unknown")
    meta = dict(out.get("_meta") or {})
    history = list(meta.get("changelog") or [])
    history.append(
        f"2026-12-15: 按真值回填 pair_audit.age_gap_days（{filled} 对有值，{missing} 对无真值）；"
        "age_rule=skip_unknown 的改为 computed，原有 within_90d 等具体标注保留"
    )
    meta["changelog"] = history
    out["_meta"] = meta
    return out, {"filled": filled, "missing": missing, "count": len(out["cases"])}


def selftest() -> int:
    truth = {"tiers": {"strictB": [
        {"doc_in": "d1", "age_gap_days": 76, "date_source": "pair_age_gap"},
        {"doc_in": "d2", "age_gap_days": None, "date_source": None},
    ]}}
    cases = {"_meta": {}, "cases": [
        {"case_id": "SEC-D3-0001", "doc_in": "d1", "pair_audit": {"age_rule": "skip_unknown"}},
        {"case_id": "SEC-D3-0002", "doc_in": "d2", "pair_audit": {"age_rule": "skip_unknown"}},
    ]}
    out, stat = fill(cases, truth)
    assert stat == {"filled": 1, "missing": 0, "count": 2}
    assert out["cases"][0]["pair_audit"]["age_gap_days"] == 76
    assert out["cases"][0]["pair_audit"]["age_rule"] == "computed"
    assert out["cases"][1]["pair_audit"]["age_gap_days"] is None
    assert out["cases"][1]["pair_audit"]["age_rule"] == "skip_unknown"
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回填 D3 可算时间差")
    parser.add_argument("--cases")
    parser.add_argument("--truth")
    parser.add_argument("--tier", default="strictB")
    parser.add_argument("--out")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not (args.cases and args.truth and args.out):
        parser.error("需要 --cases / --truth / --out")
    cases = json.loads(Path(args.cases).read_text("utf-8"))
    truth = json.loads(Path(args.truth).read_text("utf-8"))
    out, stat = fill(cases, truth, args.tier)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    Path(args.out).with_suffix(".jsonl").write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in out["cases"]), encoding="utf-8")
    print(f"{args.out}: 回填 {stat['filled']} 对（共 {stat['count']} 对，无真值 {stat['missing']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
