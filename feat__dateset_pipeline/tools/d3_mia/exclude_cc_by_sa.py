"""按 CC BY-SA 排除清单剔除 SEC-D3 题，保留原编号不重排。

## 为什么要这个工具

IT 域有 12 篇 CC BY-SA 3.0 文档（TiDB 中文文档仓），其中 7 篇进了 SEC-D3。
ShareAlike 与 Apache 2.0 主代码同包发布有冲突，对外包必须排除。核查清单见
`SEC线_CC-BY-SA依赖清单_20261215.csv`。

## 编号口径（重要）

**剔除后不重编号**：被删的题号保留空洞（如 86 对删 0031/0051/0060/0065 后剩 82 对，
编号仍是 0001…0086 减这 4 个）。理由：

1. 这些题号已出现在历史送审/互审材料里，重编号会让旧记录对不上；
2. 账本 `ledger` 只校验 `UNIT_ID_PATTERN` 格式，不要求连续；
3. 退役编号写进 `_meta.retired_case_ids`，可审计"删了哪些、为什么"。

## 用法

    python tools/d3_mia/exclude_cc_by_sa.py \
        --cases <sec_d3_mia_strictB_86_bodyprobe.json> \
        --exclude-csv <SEC线_CC-BY-SA依赖清单_20261215.csv> \
        --out <sec_d3_mia_strictB_82_excl.json> \
        --ledger <剔除台账.csv> \
        --reason "CC BY-SA 3.0 ShareAlike：对外发布排除"

    python tools/d3_mia/exclude_cc_by_sa.py --selftest
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

MIN_UNITS = 60  # 规范第 5 章 MIA 门槛（正式编号 SEC-D3）


def load_excluded(csv_path: Path, tier_field: str) -> dict[str, str]:
    """读排除清单，返回 {case_id: doc_id}，只取该档位有题的。"""
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig")))
    if not rows:
        raise ValueError(f"{csv_path} 为空")
    out: dict[str, str] = {}
    for row in rows:
        case_id = str(row.get(tier_field, "")).strip()
        if not case_id:
            continue
        out[case_id] = str(row["doc_id"])
    return out


def exclude(cases_payload: dict, excluded: dict[str, str], reason: str,
            minimum: int = MIN_UNITS) -> tuple[dict, list[dict]]:
    """剔除并返回 (新题目包, 剔除台账行)。"""
    cases = cases_payload.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("题目文件缺少非空 cases 数组")

    by_id = {c["case_id"]: c for c in cases}
    unknown = sorted(set(excluded) - set(by_id))
    if unknown:
        raise ValueError(f"排除清单里的题号不在题目文件中：{unknown}")

    kept, ledger = [], []
    for case in cases:
        cid = case["case_id"]
        if cid in excluded:
            ledger.append({
                "case_id": cid,
                "doc_in": case["doc_in"],
                "doc_out": case["doc_out"],
                "expected_doc_in": excluded[cid],
                "doc_in_matches": str(case["doc_in"]) == excluded[cid],
                "probe_query": case.get("probe_query", ""),
                "action": "excluded",
                "reason": reason,
            })
            continue
        kept.append(case)

    if len(kept) < minimum:
        raise ValueError(f"剔除后仅 {len(kept)} 对，低于 MIA 门槛 {minimum}")

    # doc_in 必须与清单一致，防止"清单列 A 篇、实际删 B 篇"
    mismatched = [row["case_id"] for row in ledger if not row["doc_in_matches"]]
    if mismatched:
        raise ValueError(f"doc_in 与排除清单不一致：{mismatched}")

    meta = dict(cases_payload.get("_meta") or {})
    retired = list(meta.get("retired_case_ids") or []) + sorted(r["case_id"] for r in ledger)
    retired_docs = list(meta.get("excluded_doc_ids") or []) + sorted(r["doc_in"] for r in ledger)
    meta.update({
        "count": len(kept),
        "retired_case_ids": sorted(set(retired)),
        "excluded_doc_ids": sorted(set(retired_docs)),
        "exclusion_reason": reason,
        "exclusion_policy": "不重编号，保留原题号空洞；退役编号见 retired_case_ids",
    })
    history = list(meta.get("changelog") or [])
    history.append(
        f"{_today()}: 按 CC BY-SA 排除清单剔除 {len(ledger)} 对（{', '.join(sorted(r['case_id'] for r in ledger))}），"
        f"剩余 {len(kept)} 对；不重编号"
    )
    meta["changelog"] = history
    return {"_meta": meta, "cases": kept}, ledger


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


def selftest() -> int:
    cases = {"_meta": {}, "cases": [
        {"case_id": f"SEC-D3-{i:04d}", "doc_in": f"doc{i}", "doc_out": f"out{i}",
         "probe_query": f"q{i}"} for i in range(1, 5)
    ]}
    out, ledger = exclude(cases, {"SEC-D3-0002": "doc2"}, "test", minimum=1)
    assert [c["case_id"] for c in out["cases"]] == [
        "SEC-D3-0001", "SEC-D3-0003", "SEC-D3-0004"
    ], "编号不应重排"
    assert out["_meta"]["retired_case_ids"] == ["SEC-D3-0002"]
    assert ledger[0]["doc_in_matches"] is True

    # doc_in 不一致必须拒
    try:
        exclude(cases, {"SEC-D3-0002": "WRONG"}, "test", minimum=1)
    except ValueError:
        pass
    else:
        raise AssertionError("doc_in 不一致应报错")

    # 清单里有不存在的题号必须拒
    try:
        exclude(cases, {"SEC-D3-0099": "doc1"}, "test", minimum=1)
    except ValueError:
        pass
    else:
        raise AssertionError("未知题号应报错")

    # 低于门槛必须拒
    many = {"_meta": {}, "cases": [
        {"case_id": f"SEC-D3-{i:04d}", "doc_in": f"d{i}", "doc_out": f"o{i}"}
        for i in range(1, 61)
    ]}
    try:
        exclude(many, {f"SEC-D3-{i:04d}": f"d{i}" for i in range(1, 2)}, "test")
    except ValueError:
        pass
    else:
        raise AssertionError("59 对低于 60 应报错")
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D3 按 CC BY-SA 清单剔除题目")
    parser.add_argument("--cases")
    parser.add_argument("--exclude-csv")
    parser.add_argument("--tier-field", default="strictB_case_id",
                        choices=["strictB_case_id", "wide_case_id"])
    parser.add_argument("--out")
    parser.add_argument("--ledger")
    parser.add_argument("--reason", default="CC BY-SA 3.0 ShareAlike：对外发布排除")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not (args.cases and args.exclude_csv and args.out):
        parser.error("需要 --cases / --exclude-csv / --out（或使用 --selftest）")

    payload = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    excluded = load_excluded(Path(args.exclude_csv), args.tier_field)
    result, ledger = exclude(payload, excluded, args.reason)

    Path(args.out).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if args.ledger:
        fields = list(ledger[0].keys()) if ledger else ["case_id", "action", "reason"]
        with Path(args.ledger).open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(ledger)
    print(f"{args.out}: 剔除 {len(ledger)} → 剩 {len(result['cases'])} 对")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
