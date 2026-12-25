"""分级测评的显式 tick 调度入口（给 CI / 定时任务调用）。

示例：
    python scripts/tier_schedule.py --level T1 --schedule-id daily `
      --first-due 2026-12-16T02:00:00+08:00 --interval-days 1

同一 schedule 的同一时段只执行一次；触发清单、状态写入报告档案的
``eval_triggers``。T0/T3 也可以通过 ``--level`` 复用同一入口。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.core.registry import default_registry  # noqa: E402
from openkb_eval.metric_driver.tiering import executable_codes_for_level  # noqa: E402
from openkb_eval.pipeline.evidence import ResultStore, default_report_store_path  # noqa: E402
from openkb_eval.pipeline.scheduler import TriggerScheduler  # noqa: E402


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("时间必须带时区")
    return parsed


def run_evaluation(args: argparse.Namespace) -> int:
    command = [
        sys.executable, "-u", str(ROOT / "scripts" / "metrics_run_adapter.py"),
        "--adapter", args.adapter, "--qa", args.qa,
        "--trigger-level", args.level, "--quiet", "--store", args.store,
    ]
    if args.formal:
        command.append("--formal")
    if args.limit is not None:
        command.extend(["--limit", str(args.limit)])
    completed = subprocess.run(command, cwd=str(ROOT), check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"评测子进程失败：退出码 {completed.returncode}")
    return completed.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--level", required=True, choices=["T0", "T1", "T2", "T3"])
    ap.add_argument("--schedule-id", required=True)
    ap.add_argument("--first-due", required=True, help="带时区 ISO 时间")
    ap.add_argument("--interval-days", type=int, default=1)
    ap.add_argument("--now", default="", help="带时区 ISO 时间；默认当前时间")
    ap.add_argument("--adapter", default="fg_whitebox")
    ap.add_argument("--qa", default="eval/datasets/LOCAL-2026/qa.jsonl")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--formal", action="store_true")
    ap.add_argument("--store", default=default_report_store_path())
    args = ap.parse_args()
    try:
        first_due = _aware(args.first_due)
        now = _aware(args.now) if args.now else datetime.now().astimezone()
        registry = default_registry()
        store_path = Path(args.store) if Path(args.store).is_absolute() else ROOT / args.store
        qa_path = Path(args.qa) if Path(args.qa).is_absolute() else ROOT / args.qa
        args.store = str(store_path)
        args.qa = str(qa_path)
        store = ResultStore(store_path)
        scheduler = TriggerScheduler(registry, store)
        codes = executable_codes_for_level(args.level, formal=args.formal)

        def execute(_codes: tuple[str, ...]) -> int:
            return run_evaluation(args)

        result = scheduler.tick(
            args.schedule_id, first_due, now, execute,
            interval_days=args.interval_days,
            level=args.level, codes=codes,
            extra={"source": "tier_schedule", "formal": args.formal},
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"分级调度失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "scheduled": result is not None,
        "schedule_id": args.schedule_id,
        "level": args.level,
        "now": now.isoformat(),
        "exit_code": result if isinstance(result, int) else None,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
