"""适配器 SLO 检查（CI / 夜间任务用）：阈值 + 相对基线回归拦截。

    python scripts/slo_check.py --targets openkb,llama,mock --n 100
    python scripts/slo_check.py --update-baseline            # 重新记录基线
    python scripts/slo_check.py --json                       # 机读输出

判据（与周目标一致）：
    白盒 OpenKB  retrieve p95 ≤ 60 ms
    灰盒 Llama   retrieve p95 ≤ 30 ms
    黑盒 mock    retrieve p95 ≤ 3 ms
    相对基线     p95 慢 > 15% 即失败

基线默认 `eval/benchmarks/slo_baseline.json`（机器相关，不入库）；首次运行会先生成基线并
以退出码 0 结束，并明确说明"本次只建基线、未做回归判定"。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_BASELINE = ROOT / "eval" / "benchmarks" / "slo_baseline.json"

from openkb_eval.probes.slo import (  # noqa: E402 - 纯判定逻辑与控制台共用
    REGRESSION_LIMIT,
    THRESHOLDS,
    evaluate,
)


def _load_baseline(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"基线读取失败（{path}）：{exc}", file=sys.stderr)
        return None


def _write_baseline(path: Path, results: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "results": results}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _format(report: dict) -> str:
    lines = ["target                  probe      p95(ms)  阈值    基线      回归    结果"]
    for check in report["checks"]:
        regression = "—" if check["regression"] is None else f"{check['regression'] * 100:+.1f}%"
        limit = "—" if check["limit_ms"] is None else f"{check['limit_ms']:.0f}"
        base = "—" if check["baseline_p95_ms"] is None else f"{check['baseline_p95_ms']:.2f}"
        lines.append(f"{check['target']:<23} {check['probe']:<9} {check['p95_ms']:>8.2f}  "
                     f"{limit:>6}  {base:>8}  {regression:>7}  {'PASS' if check['ok'] else 'FAIL'}")
        for reason in check["reasons"]:
            lines.append(f"  └─ {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="适配器 SLO 检查")
    parser.add_argument("--targets", default="openkb,llama,mock")
    parser.add_argument("--n", type=int, default=100)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument("--regression", type=float, default=REGRESSION_LIMIT,
                        help="相对基线的最大涨幅（0.15 = 15%%）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(ROOT / "scripts"))
    import bench_adapters  # noqa: PLC0415 - 只有真正跑测量时才需要重依赖

    targets = [item.strip() for item in args.targets.split(",") if item.strip()]
    results = bench_adapters.collect(targets, args.n, args.k)

    baseline_path = Path(args.baseline)
    baseline = _load_baseline(baseline_path)
    if args.update_baseline or baseline is None:
        _write_baseline(baseline_path, results)
        if args.json:
            print(json.dumps({"baseline_written": str(baseline_path), "results": results},
                             ensure_ascii=False, indent=2))
        else:
            print(f"基线已写入 {baseline_path}（本次只建基线，未做回归判定）")
        return 0

    report = evaluate(results, baseline, regression_limit=args.regression)
    payload = {**report, "baseline": str(baseline_path), "results": results}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(_format(report))
        print(f"\n{'SLO 通过' if report['ok'] else 'SLO 未通过'}："
              f"{len(report['failed'])}/{len(report['checks'])} 项失败")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
