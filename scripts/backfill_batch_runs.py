"""把已有运行档案的批次挂到对应的 RUN 记录上。

早期批次只保存了 batch_id，没有保存它属于哪条 RUN。RUN 文件在批次写完后
生成，且 `created_at` 取本地时间；这里按“同适配器、批次完成后最近一条 RUN”
反查并写入 `eval_batch_runs`。

新运行会在 metrics_run_adapter 写 RUN 时自动绑定，不需要再跑这个脚本。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openkb_eval.pipeline.evidence import ResultStore, default_report_store_path  # noqa: E402


def local_timezone():
    return datetime.now().astimezone().tzinfo


def run_created_at(value: str, tz) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def load_runs(runs_dir: Path) -> list[dict]:
    items = []
    for path in sorted(runs_dir.glob("RUN-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        system = data.get("system") or {}
        adapter = system.get("adapter_name")
        if not data.get("run_id") or not adapter or not data.get("created_at"):
            continue
        items.append(
            {
                "run_id": data["run_id"],
                "adapter_id": adapter,
                "created_at": run_created_at(str(data["created_at"]), local_timezone()),
            }
        )
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description="回填 RUN 与 batch 的对应关系")
    parser.add_argument(
        "--store", default=default_report_store_path(),
        help="报告档案 SQLite 路径（默认 %s）" % default_report_store_path(),
    )
    parser.add_argument("--runs", default=str(ROOT / "eval" / "runs"), help="RUN JSON 目录")
    parser.add_argument("--apply", action="store_true", help="写入档案；默认只打印映射")
    args = parser.parse_args()

    store = ResultStore(args.store)
    tz = local_timezone()
    runs = load_runs(Path(args.runs))
    batches = store.runs()

    by_adapter: dict[str, list[dict]] = {}
    for run in runs:
        by_adapter.setdefault(run["adapter_id"], []).append(run)
    for items in by_adapter.values():
        items.sort(key=lambda item: item["created_at"])

    mapping: dict[str, str] = {}
    unlinked = []
    for batch in sorted(batches, key=lambda item: item.get("finished_at") or ""):
        scope = batch.get("scope") or {}
        adapter = scope.get("adapter_id")
        finished = batch.get("finished_at")
        if not adapter or not finished:
            unlinked.append((batch.get("batch_id"), "缺少适配器或结束时间"))
            continue
        # RUN 的 created_at 只精确到秒；批次时间带微秒。按秒比较，
        # 否则同一秒完成的批次会被误挂到下一条 RUN。
        finished_at = datetime.fromisoformat(finished).astimezone(tz).replace(microsecond=0)
        candidate = next(
            (r for r in by_adapter.get(adapter, []) if r["created_at"] >= finished_at),
            None,
        )
        if candidate is None:
            unlinked.append((batch.get("batch_id"), "找不到在该批次之后生成的 RUN"))
            continue
        mapping[str(batch["batch_id"])] = candidate["run_id"]

    print(f"找到 {len(mapping)} 个批次映射，{len(unlinked)} 个未映射")
    for batch_id, run_id in sorted(mapping.items(), key=lambda item: (item[1], item[0])):
        print(f"  {run_id} <- {batch_id}")
    for batch_id, reason in unlinked:
        print(f"  [未映射] {batch_id}: {reason}")

    if args.apply and mapping:
        by_run: dict[str, list[str]] = {}
        for batch_id, run_id in mapping.items():
            by_run.setdefault(run_id, []).append(batch_id)
        for run_id, batch_ids in by_run.items():
            store.bind_batch_runs(run_id, batch_ids)
        print(f"已写入 {len(mapping)} 条 RUN 与批次关系")
    elif not args.apply:
        print("（预览模式；加 --apply 才会写入档案）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
