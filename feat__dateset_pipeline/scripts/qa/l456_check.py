#!/usr/bin/env python3
"""L4 / L5 / L6 三项验收检查器（v1.3 §7.4 七层验收的第 4~6 层）。

为什么单独写一个脚本
--------------------
`e2e_accept.sh` 原来对 L4~L6 只写「BLOCKED：数据未到位」，没有判定逻辑。数据到位时
别人还得现写。本脚本把《验收清单 v1.2》第七~九章的检查项**固化为可执行断言**：
数据不在 → BLOCKED（不是 FAIL）；数据在但不合格 → FAIL；合格 → PASS。

覆盖范围（对应《验收清单 v1.2》）
--------------------------------
L4 过程证据：L4-01 记录全量存在 / L4-02 不可删改（时间戳与覆盖写痕迹）/ L4-03 抽样比 ≥10% /
             L4-04 κ 可复现（用 grades_a/grades_b 重算，误差 <1e-6）
             L4-05「防锚定界面」需人工，本脚本只登记为 MANUAL，不自动判 PASS
L5 防作弊： L5-01 金丝雀题 20~30 / L5-02 正确率 100% / L5-03 批次重复率 ≤5%
            L5-04 泄题、L5-05 抄文档需外部语料，无输入时记 BLOCKED
L6 抽检：   L6-01 内检抽样 ≥10% / L6-03 甲方结论归档（未归档只能记 PENDING，不得 PASS）
            L6-02 甲方抽检申请由林业森发起，本脚本只能核对回执是否存在

用法
----
    .venv/bin/python scripts/qa/l456_check.py --batch B-2026-11-09 \
        --labeled data/labeled/ --iaa data/labeled/iaa_record.jsonl \
        --canary data/_meta/canary.jsonl --quota QA-D1=500 \
        --out data/_meta/acceptance/B-2026-11-09.l456.json

退出码：0 无 FAIL（可有 BLOCKED/PENDING/MANUAL）；1 有 FAIL；2 参数错误
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REQUIRED_LABEL_FIELDS = ("unit_id", "annotator", "verdict", "verified_at")
GRADE_KEYS = ("grades_a", "grades_b")


@dataclass
class Item:
    layer: str
    name: str
    status: str  # PASS / FAIL / BLOCKED / PENDING / MANUAL
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)


class Report:
    def __init__(self, batch: str) -> None:
        self.batch = batch
        self.items: list[Item] = []

    def add(self, layer: str, name: str, status: str, detail: str, **evidence: Any) -> None:
        self.items.append(Item(layer, name, status, detail, evidence))
        print(f"  [{status:<7}] {layer} {name} — {detail}")

    def layer_status(self, layer: str) -> str:
        states = {i.status for i in self.items if i.layer == layer}
        for s in ("FAIL", "BLOCKED", "PENDING", "MANUAL", "PASS"):
            if s in states:
                return s
        return "BLOCKED"

    def payload(self) -> dict[str, Any]:
        layers = sorted({i.layer for i in self.items})
        return {
            "batch": self.batch,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "layers": {name: self.layer_status(name) for name in layers},
            "items": [
                {
                    "layer": i.layer,
                    "name": i.name,
                    "status": i.status,
                    "detail": i.detail,
                    "evidence": i.evidence,
                }
                for i in self.items
            ],
        }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------------------------------------------------------- L4
def cohen_kappa(a: list[Any], b: list[Any]) -> float | None:
    """Cohen's κ（无 sklearn 依赖；多类别标签逐点计算）。"""
    if not a or len(a) != len(b):
        return None
    n = len(a)
    cats = set(a) | set(b)
    if len(cats) <= 1:
        return 1.0 if a == b else 0.0
    po = sum(1 for x, y in zip(a, b, strict=False) if x == y) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum((ca[c] / n) * (cb[c] / n) for c in cats)
    if pe >= 1:
        return 1.0 if po >= 1 else 0.0
    return (po - pe) / (1 - pe)


def labeled_files(labeled_dir: Path, iaa_file: Path) -> list[Path]:
    """labeled_dir 下除 iaa_record 外的核实记录文件（IAA 是抽样复算，不是逐条核实记录）。"""
    return [
        p
        for p in sorted(labeled_dir.glob("*.jsonl"))
        if p.resolve() != iaa_file.resolve() and "iaa" not in p.name.lower()
    ]


def check_l4(rep: Report, labeled_dir: Path, iaa_file: Path, expected_units: int | None) -> None:
    verify_files = labeled_files(labeled_dir, iaa_file) if labeled_dir.is_dir() else []
    if not verify_files:
        rep.add("L4", "L4-01 核实记录", "BLOCKED", f"{labeled_dir} 下无核实记录 jsonl（S4 未产出）")
        rep.add("L4", "L4-02 不可删改", "BLOCKED", "无记录可查")
        rep.add("L4", "L4-03 抽样比", "BLOCKED", "无记录可查")
        rep.add("L4", "L4-04 κ 可复现", "BLOCKED", "无 iaa_record")
        rep.add("L4", "L4-05 防锚定", "MANUAL", "需人工登录核实工作台核对界面", manual="李悦")
        return

    records: list[dict[str, Any]] = []
    for p in verify_files:
        records.extend(read_jsonl(p))
    ids = [str(r.get("unit_id")) for r in records if r.get("unit_id")]
    missing_fields = [
        r.get("unit_id") for r in records if any(k not in r for k in REQUIRED_LABEL_FIELDS)
    ]
    dup = [uid for uid, c in Counter(ids).items() if c > 1]

    status = "PASS"
    detail = f"{len(records)} 条记录，{len(set(ids))} 个 unit_id"
    if missing_fields:
        status = "FAIL"
        detail += f"；{len(missing_fields)} 条缺必填字段"
    if expected_units and len(set(ids)) < expected_units:
        status = "FAIL"
        detail += f"；覆盖 {len(set(ids))}/{expected_units}，未达 100%"
    rep.add(
        "L4",
        "L4-01 核实记录",
        status,
        detail,
        records=len(records),
        unique_ids=len(set(ids)),
        missing_fields=missing_fields[:5],
    )

    # L4-02：时间戳分布 + 覆盖写
    # 判据：同一秒内出现多条记录即视为批量生成特征（真人逐条核实不可能撞秒）。
    # 原写法「重复时间戳种类数 / 总条数 > 0.5」逻辑有误——全批同一秒时比值只有 1/N。
    stamps = [str(r.get("verified_at")) for r in records if r.get("verified_at")]
    same_second = {s: c for s, c in Counter(stamps).items() if c > 1}
    annotators = Counter(str(r.get("annotator")) for r in records)
    problems = []
    if dup:
        problems.append(f"{len(dup)} 个 unit_id 出现多次（疑似覆盖写）")
    if same_second:
        worst = max(same_second.values())
        problems.append(f"{len(same_second)} 个时间戳重复，最多同秒 {worst} 条（疑似批量生成）")
    rep.add(
        "L4",
        "L4-02 不可删改",
        "FAIL" if problems else "PASS",
        "；".join(problems) if problems else "无覆盖写与批量时间戳特征",
        duplicate_ids=dup[:5],
        annotators=dict(annotators),
    )

    # L4-03：抽样比
    if not iaa_file.is_file():
        rep.add("L4", "L4-03 抽样比", "BLOCKED", f"{iaa_file} 不存在")
        rep.add("L4", "L4-04 κ 可复现", "BLOCKED", "无 iaa_record")
    else:
        iaa = read_jsonl(iaa_file)
        ratio = len(iaa) / max(len(set(ids)), 1)
        rep.add(
            "L4",
            "L4-03 抽样比",
            "PASS" if ratio >= 0.10 else "FAIL",
            f"{len(iaa)}/{len(set(ids))} = {ratio:.1%}（要求 ≥10%）",
            sampled=len(iaa),
            population=len(set(ids)),
        )
        bad = []
        for rec in iaa:
            if not all(k in rec for k in GRADE_KEYS):
                bad.append(f"{rec.get('unit_id')}: 缺 grades")
                continue
            k = cohen_kappa(rec[GRADE_KEYS[0]], rec[GRADE_KEYS[1]])
            recorded = rec.get("κ", rec.get("kappa"))
            if k is None or recorded is None or abs(k - float(recorded)) >= 1e-6:
                bad.append(f"{rec.get('unit_id')}: 重算 {k} vs 记录 {recorded}")
        rep.add(
            "L4",
            "L4-04 κ 可复现",
            "FAIL" if bad else "PASS",
            f"{len(iaa) - len(bad)}/{len(iaa)} 条一致"
            if not bad
            else f"{len(bad)} 条不一致：{bad[:3]}",
        )
    rep.add("L4", "L4-05 防锚定", "MANUAL", "需人工登录核实工作台核对界面", manual="李悦")


# ---------------------------------------------------------------- L5
def check_l5(rep: Report, canary_file: Path, units_file: Path | None) -> None:
    if not canary_file.is_file():
        rep.add("L5", "L5-01 金丝雀数量", "BLOCKED", f"{canary_file} 不存在")
        rep.add("L5", "L5-02 金丝雀正确率", "BLOCKED", "无金丝雀标定结果")
    else:
        rows = read_jsonl(canary_file)
        n = len(rows)
        rep.add(
            "L5",
            "L5-01 金丝雀数量",
            "PASS" if 20 <= n <= 30 else "FAIL",
            f"{n} 道（要求 20~30）",
        )
        correct = [r for r in rows if r.get("predicted") == r.get("expected")]
        rate = len(correct) / n if n else 0.0
        rep.add(
            "L5",
            "L5-02 金丝雀正确率",
            "PASS" if n and len(correct) == n else "FAIL",
            f"{len(correct)}/{n} = {rate:.0%}（要求 100%，错 1 道即整批不可信）",
        )

    if units_file and units_file.is_file():
        rows = read_jsonl(units_file)
        texts = [
            str(
                (r.get("case") if isinstance(r.get("case"), dict) else r).get("question")
                or (r.get("case") if isinstance(r.get("case"), dict) else r).get("case")
                or ""
            )
            for r in rows
        ]
        texts = [t for t in texts if t]
        dup_ratio = 1 - len(set(texts)) / len(texts) if texts else 0.0
        rep.add(
            "L5",
            "L5-03 批次重复率",
            "PASS" if dup_ratio <= 0.05 else "FAIL",
            f"{dup_ratio:.1%}（要求 ≤5%，按去重后条数计）",
            total=len(texts),
            unique=len(set(texts)),
        )
    else:
        rep.add("L5", "L5-03 批次重复率", "BLOCKED", "未提供题目文件")
    rep.add("L5", "L5-04 泄题检测", "BLOCKED", "需公开语料/往期批次对照库，当前未提供")
    rep.add("L5", "L5-05 抄文档检测", "BLOCKED", "需 source chunk 对照，当前未提供")


# ---------------------------------------------------------------- L6
def check_l6(rep: Report, iaa_file: Path, population: int | None, receipt: Path) -> None:
    if population is None:
        rep.add("L6", "L6-01 内检抽样", "BLOCKED", "未给出批次总体单元数")
    elif not iaa_file.is_file():
        rep.add("L6", "L6-01 内检抽样", "BLOCKED", f"{iaa_file} 不存在")
    else:
        n = len(read_jsonl(iaa_file))
        ratio = n / population
        rep.add(
            "L6",
            "L6-01 内检抽样",
            "PASS" if ratio >= 0.10 else "FAIL",
            f"{n}/{population} = {ratio:.1%}（要求 ≥10%）",
        )
    rep.add(
        "L6", "L6-02 甲方抽检发起", "MANUAL", "由项目负责人发起，QA 只核对回执", manual="林业森"
    )
    if receipt.is_file():
        rep.add("L6", "L6-03 甲方结论归档", "PASS", f"回执存在：{receipt.name}")
    else:
        rep.add(
            "L6",
            "L6-03 甲方结论归档",
            "PENDING",
            "甲方抽检结论未回，不得宣布通过（清单 §九）",
        )


# ---------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="L4/L5/L6 验收检查器")
    p.add_argument("--batch", required=True)
    p.add_argument("--labeled", type=Path, default=Path("data/labeled"))
    p.add_argument("--iaa", type=Path, default=Path("data/labeled/iaa_record.jsonl"))
    p.add_argument("--canary", type=Path, default=Path("data/_meta/canary.jsonl"))
    p.add_argument("--units", type=Path, default=None, help="题目文件（用于 L5-03 重复率）")
    p.add_argument("--population", type=int, default=None, help="批次总体单元数")
    p.add_argument("--quota", action="append", default=[], help="形如 QA-D1=500，可多次（仅记录）")
    p.add_argument("--receipt", type=Path, default=Path("data/_meta/甲方抽检回执.md"))
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args(argv)

    rep = Report(args.batch)
    print("=" * 66)
    print(f" L4/L5/L6 验收检查 — 批次 {args.batch}")
    print("=" * 66)

    print("\n── L4 过程证据 ──")
    check_l4(rep, args.labeled, args.iaa, args.population)
    print("\n── L5 防作弊 ──")
    check_l5(rep, args.canary, args.units)
    print("\n── L6 抽检 ──")
    check_l6(rep, args.iaa, args.population, args.receipt)

    payload = rep.payload()
    if args.quota:
        payload["quota_declared"] = dict(x.split("=", 1) for x in args.quota)
    print("\n" + "=" * 66)
    print(" 层结论:", payload["layers"])
    has_fail = any(i.status == "FAIL" for i in rep.items)
    print(f" 终态: {'FAIL' if has_fail else 'NO_FAIL（含 BLOCKED/PENDING/MANUAL）'}")
    print("=" * 66)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"报告：{args.out}")
    return 1 if has_fail else 0


if __name__ == "__main__":
    sys.exit(main())
