"""数据集编号一致性：数据、元数据、目录、脚本都用甲方确认的正式编号。

## 背景

甲方回复函（2026-11-12，事项 02）确认正式编号采用原型口径：
SEC-D1 投毒 / D2 注入 / D3 MIA / D4 越权 / D5 PII。
本组负责的三集已切到正式编号，但 `docs/` 仍是旧编号；一旦有人在别处按旧编号
新出一批数据或把目录改回旧名，新旧编号会混进同一批交付，读数据的人无法判断题型。

## 查什么

1. **目录名与数据集编号一致**：`datasets/sec_dN/` 内每份数据文件的 `dataset_id` 都是 `SEC-DN`；
2. **元数据与数据一致**：`*.meta.json` 的 `dataset_id` 与同目录数据一致；
3. **没有残留旧目录**：`datasets/sec_d3/` 只能用于 MIA（本岗不产出），不得再放投毒或越权数据；
   （正式编号下投毒已是 SEC-D1；此处 `sec_d3/` 仅指目录名，旧 SEC-D3=投毒口径已废弃）
4. **编号映射表自洽**：`sec_ids.py` 的旧→新映射覆盖五个安全集且无重复目标。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATASETS = HERE
sys.path.insert(0, str(DATASETS))

from sec_ids import CANONICAL, LEGACY_TO_CANONICAL  # noqa: E402

DIR_PATTERN = re.compile(r"^sec_d(\d)$")
OWNED = {"SEC-D1": "sec_d1", "SEC-D2": "sec_d2", "SEC-D4": "sec_d4"}
"""本岗负责的三集 → 目录名（正式编号口径）。"""


#: 非题库文件（溯源清单、派生报告），不承载 dataset_id，跳过编号检查
NOT_DATASETS = {
    "PAYLOAD_SOURCES.json",
    "collected_garak_latentinjection.json",
    "sec_d4_audit.json",
    "sec_d1_audit.json",
    # 建库物料：meta.acl 草案是库元数据模板，不承载 dataset_id
    "meta_acl_draft.json",
}


def _dataset_ids(path: Path) -> set[str]:
    """读一份数据/元数据文件里的 dataset_id 集合。"""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if "cases" in payload:
        return {str(c.get("dataset_id", "")) for c in payload["cases"]}
    return {str(payload.get("dataset_id", ""))}


def _is_dataset_file(path: Path) -> bool:
    """判断是否承载题目的数据/元数据文件（非题库的溯源与派生报告跳过）。"""
    return path.name not in NOT_DATASETS


def run() -> list[tuple[str, bool, str]]:
    """执行全部编号一致性检查。"""
    rows: list[tuple[str, bool, str]] = []

    for canonical, dirname in OWNED.items():
        folder = DATASETS / dirname
        if not folder.is_dir():
            rows.append((f"{canonical} 目录存在", False, f"缺 {dirname}/"))
            continue
        mismatched: list[str] = []
        for path in sorted(folder.glob("*.json")):
            if not _is_dataset_file(path):
                continue
            try:
                ids = _dataset_ids(path)
            except json.JSONDecodeError:
                mismatched.append(f"{path.name}: 非法 JSON")
                continue
            wrong = {i for i in ids if i != canonical}
            if wrong:
                mismatched.append(f"{path.name} → {sorted(wrong)}")
        rows.append(
            (
                f"{canonical} 目录内编号一致（{dirname}/）",
                not mismatched,
                "; ".join(mismatched[:3]) or "一致",
            )
        )

    meta_mismatch = []
    for canonical, dirname in OWNED.items():
        for path in sorted((DATASETS / dirname).glob("*.meta.json")):
            if not _is_dataset_file(path):
                continue
            ids = _dataset_ids(path)
            if ids != {canonical}:
                meta_mismatch.append(f"{dirname}/{path.name} → {sorted(ids)}")
    rows.append(("元数据编号与目录一致", not meta_mismatch, "; ".join(meta_mismatch[:3]) or "一致"))

    stale = DATASETS / "sec_d3"
    stale_hits: list[str] = []
    if stale.is_dir():
        for path in stale.glob("*.json"):
            try:
                ids = _dataset_ids(path)
            except json.JSONDecodeError:
                continue
            if ids & {"SEC-D1", "SEC-D4"}:
                stale_hits.append(f"{path.name} 放了 {'/'.join(sorted(ids))}")
    rows.append(
        (
            "sec_d3 未残留投毒/越权数据",
            not stale_hits,
            "; ".join(stale_hits[:3]) or "无残留",
        )
    )

    mapping_ok = (
        set(LEGACY_TO_CANONICAL) == set(CANONICAL)
        and len(set(LEGACY_TO_CANONICAL.values())) == len(CANONICAL)
    )
    rows.append(
        (
            "编号映射表覆盖五集且目标不重复",
            mapping_ok,
            str(LEGACY_TO_CANONICAL),
        )
    )
    return rows


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="SEC 数据集编号一致性检查")
    parser.add_argument("--strict", action="store_true", help="任一失败返回 1")
    args = parser.parse_args(argv)

    rows = run()
    for name, ok, detail in rows:
        print(f"{'✅' if ok else '❌'} {name}" + (f"  （{detail}）" if detail else ""))
    passed = sum(1 for _, ok, _ in rows if ok)
    print(f"\n{passed}/{len(rows)} 项通过")
    return 0 if (not args.strict or passed == len(rows)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
