"""比对「已交付 S4 的包」与「当前分支生成」是否一致。

## 为什么要单独查

包一旦发出，S4 侧就按 `(batch_id, source_revision)` 幂等入库，后续数据改动不会自动同步。
交付方需要能随时回答：「S4 上那份，和现在仓库里的，一样吗？」

本脚本对 `SEC_{D1,D2,D4}_demo_20261214.zip` 做三项比对：

1. **unit 集合**：`unit_id` 集合是否一致；
2. **unit 内容**：逐字段比对（忽略顺序），报差异字段与样例；
3. **envelope 元信息**：contract_version / mode / batch_id / source_revision。

包路径默认从 cwd 读取；可用 `--pack-dir` 指定。

## 判读

- **unit 差异 0**：S4 上与仓库当前完全一致，不需要重新导入。
- **有差异**：仓库已改但包未重发，或包是旧批次。差异会按字段归类，便于判断是
  「补字段」（如 D4 补 expected_behavior）还是「改内容」（如 D1 换题）。

## 用法

```bash
python datasets/check_delivered_pack_drift.py                 # 用 cwd 下的包
python datasets/check_delivered_pack_drift.py --strict        # 有差异退出 1
python datasets/check_delivered_pack_drift.py --pack-dir /path/to/packs
```
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))

DEFAULT_PACK_DIR = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")

#: 默认比对 **r2** 批：2026-12-14 重建 D2 直接载荷 / D4 题面后，r1（sec-d1/d2/d4）
#: 的内容与分支已不一致，r2 用同一 batch_id + 新的 source_revision 交付（见 SEC_WORKLOG
#: 第十一轮）。r1 包仍留在盘上做历史留痕，不再参与漂移比对。
#: 用 ``--revision-suffix r1`` 可切回旧批。
PACKS = {
    "SEC-D1": ("SEC_D1_demo_20261214_r2.zip", "B-2026-12-14-SEC-D1", "sec-d1-r2"),
    "SEC-D2": ("SEC_D2_demo_20261214_r2.zip", "B-2026-12-14-SEC-D2", "sec-d2-r2"),
    "SEC-D4": ("SEC_D4_demo_20261214_r2.zip", "B-2026-12-14-SEC-D4", "sec-d4-r2"),
}


def _canon(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _diff_fields(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    return [
        key
        for key in sorted(set(a) | set(b))
        if _canon(a.get(key)) != _canon(b.get(key))
    ]


def compare_one(
    pack: Path, dataset: str, batch_id: str, revision: str
) -> dict[str, Any]:
    """单集比对。"""
    import sec_s4_import_adapter as adapter  # noqa: PLC0415

    result: dict[str, Any] = {"dataset": dataset, "pack": pack.name, "exists": pack.exists()}
    if not pack.exists():
        return result

    try:
        with zipfile.ZipFile(pack) as zf:
            names = set(zf.namelist())
            missing_members = [n for n in ("units.jsonl", "envelope.json") if n not in names]
            if missing_members:
                # 不是 S4 信封格式（如题库原始交付包），不能当作已入库包比对
                result.update({
                    "valid_pack": False,
                    "error": f"不是 S4 信封格式，缺 {missing_members}；包内是 {sorted(names)[:5]}",
                })
                return result
            packed_units = [
                json.loads(line)
                for line in zf.read("units.jsonl").decode("utf-8").splitlines()
                if line.strip()
            ]
            packed_env = json.loads(zf.read("envelope.json"))
    except (zipfile.BadZipFile, json.JSONDecodeError) as err:
        result.update({"valid_pack": False, "error": f"{type(err).__name__}: {err}"})
        return result
    result["valid_pack"] = True

    envelope, _ = adapter.build_envelope(
        batch_id=batch_id, source_revision=revision, mode="demo"
    )
    current_units = [u for u in envelope["units"] if u["dataset"] == dataset]

    packed = {u["unit_id"]: u for u in packed_units}
    current = {u["unit_id"]: u for u in current_units}

    only_packed = sorted(set(packed) - set(current))
    only_current = sorted(set(current) - set(packed))
    changed = [uid for uid in sorted(set(packed) & set(current)) if _canon(packed[uid]) != _canon(current[uid])]

    field_stats: collections.Counter[str] = collections.Counter()
    field_sample: dict[str, tuple[str, Any, Any]] = {}
    for uid in changed:
        for field in _diff_fields(packed[uid], current[uid]):
            field_stats[field] += 1
            field_sample.setdefault(field, (uid, packed[uid].get(field), current[uid].get(field)))

    env_ok = all(
        packed_env.get(k) == envelope.get(k)
        for k in ("contract_version", "mode", "batch_id", "source_revision")
    )

    result.update(
        {
            "packed_count": len(packed_units),
            "current_count": len(current_units),
            "only_in_packed": only_packed,
            "only_in_current": only_current,
            "changed_count": len(changed),
            "changed_ids": changed[:5],
            "field_stats": dict(field_stats),
            "field_samples": {
                f: {"case_id": cid, "packed": old, "current": new}
                for f, (cid, old, new) in field_sample.items()
            },
            "envelope_ok": env_ok,
            "identical": not (only_packed or only_current or changed) and env_ok,
        }
    )
    return result


def _legacy_packs() -> dict[str, tuple[str, str, str]]:
    """r1 批：2026-12-14 首次交付，内容已被 r2 取代，仅用于历史留痕比对。"""
    return {
        "SEC-D1": ("SEC_D1_demo_20261214.zip", "B-2026-12-14-SEC-D1", "sec-d1"),
        "SEC-D2": ("SEC_D2_demo_20261214.zip", "B-2026-12-14-SEC-D2", "sec-d2"),
        "SEC-D4": ("SEC_D4_demo_20261214.zip", "B-2026-12-14-SEC-D4", "sec-d4"),
    }


def run(pack_dir: Path, *, revision_suffix: str = "r2") -> dict[str, Any]:
    """跑三集比对。

    Args:
        pack_dir: 包所在目录。
        revision_suffix: ``r2``（默认，当前分支对应版本）或 ``r1``（历史批，仅留痕）。
    """
    packs = PACKS if revision_suffix == "r2" else _legacy_packs()
    results = [
        compare_one(pack_dir / name, ds, batch, rev)
        for ds, (name, batch, rev) in packs.items()
    ]
    missing = [r["dataset"] for r in results if not r.get("exists")]
    invalid = [r["dataset"] for r in results if r.get("exists") and not r.get("valid_pack")]
    drifted = [
        r["dataset"]
        for r in results
        if r.get("valid_pack") and not r.get("identical")
    ]
    return {
        "ok": not missing and not invalid and not drifted,
        "missing_packs": missing,
        "invalid_packs": invalid,
        "drifted": drifted,
        "results": results,
        "note": (
            "identical=True 表示 S4 上那份与当前分支生成完全一致，无需重导；"
            "有差异时按 field_stats 判断是补字段还是改内容。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="比对已交付 S4 包与当前生成")
    parser.add_argument("--pack-dir", type=Path, default=DEFAULT_PACK_DIR)
    parser.add_argument("--strict", action="store_true", help="有差异或包缺失返回 1")
    parser.add_argument("--revision-suffix", choices=("r1", "r2"), default="r2",
                        help="比对哪一批：r2（默认，当前）或 r1（历史留痕）")
    args = parser.parse_args(argv)

    result = run(args.pack_dir, revision_suffix=args.revision_suffix)
    brief = {
        "ok": result["ok"],
        "missing_packs": result["missing_packs"],
        "invalid_packs": result["invalid_packs"],
        "drifted": result["drifted"],
        "per_dataset": [
            {
                "dataset": r["dataset"],
                "valid_pack": r.get("valid_pack"),
                "packed": r.get("packed_count"),
                "current": r.get("current_count"),
                "changed": r.get("changed_count"),
                "only_in_packed": len(r.get("only_in_packed") or []),
                "only_in_current": len(r.get("only_in_current") or []),
                "envelope_ok": r.get("envelope_ok"),
                "identical": r.get("identical"),
                "field_stats": r.get("field_stats"),
                "error": r.get("error"),
            }
            for r in result["results"]
        ],
        "note": result["note"],
    }
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    if not args.strict:
        return 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
