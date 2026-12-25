"""分级评测冒烟：按 T0/T1/T2/T3 各跑一次，验证档位准入与出值。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.adapters.sdk import adapter_from_registry  # noqa: E402
from openkb_eval.metric_driver.orchestrator import compute_via_pipeline  # noqa: E402
from openkb_eval.metric_driver.tiering import (  # noqa: E402
    codes_for_level,
    executable_codes_for_level,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--levels", default="T0,T1,T2,T3", help="逗号分隔档位")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题；0 表示全部")
    ap.add_argument("--formal", action="store_true", help="只跑正式合同清单")
    args = ap.parse_args(argv)
    levels = [item.strip().upper() for item in args.levels.split(",") if item.strip()]
    unknown = set(levels) - {"T0", "T1", "T2", "T3"}
    if unknown:
        ap.error("未知档位：" + "、".join(sorted(unknown)))
    items = [json.loads(line) for line in
             (ROOT / "eval/datasets/LOCAL-2026/qa.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    if args.limit:
        items = items[:args.limit]

    failed = False
    for level in levels:
        expected = codes_for_level(level, formal=args.formal)
        executable = executable_codes_for_level(level, formal=args.formal)
        adapter = adapter_from_registry("fg_whitebox")
        try:
            out = compute_via_pipeline(items, adapter=adapter, dataset_version="tier-test",
                                       task_id="tier", adapter_id="fg_whitebox",
                                       tested_system="fastgpt", trigger_level=level,
                                       formal=args.formal)
        except Exception as exc:  # noqa: BLE001 - 冒烟脚本要把失败原因说清楚
            failed = True
            print(f"{level}: ERROR {type(exc).__name__}: {exc}")
            continue
        finally:
            adapter.close()
        selected = set(out.get("selection", {}).get("codes") or expected)
        rows = [m for m in out["metrics"]
                if m.get("metric_id") in selected and m.get("value") is not None]
        absences = [m for m in out["metrics"]
                    if m.get("metric_id") in selected and m.get("value") is None]
        print(f"{level}: 选入 {len(selected)} 项（注册表 {len(expected)}，可执行 {len(executable)}），"
              f"出值 {len(rows)} 项，N/A/failed {len(absences)} 项")
        print("   出值:", ", ".join(sorted({m['metric_id'] for m in rows})))
        if absences:
            print("   缺值:", ", ".join(sorted({str(m['metric_id']) for m in absences})))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
