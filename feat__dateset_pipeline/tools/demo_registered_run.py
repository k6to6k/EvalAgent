"""合成数据演示注册表触发、CI判断和持久化；不请求外部模型或适配器。"""
from __future__ import annotations
import argparse
from dataclasses import asdict
import json
from datetime import datetime, timezone
from time import sleep
from uuid import uuid4

from demo_engine import DemoClient, demo_plan, synthetic_only
from openkb_eval.core.registry import default_registry
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.scheduler import TriggerScheduler, ci_gate, run_registered_batch


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--event-id', required=True, help='同事件不会重复执行；重新运行须用新ID')
    parser.add_argument('--level', choices=('T0', 'T1', 'T2', 'T3'), default='T0')
    parser.add_argument('--store', default='runs/registered.sqlite3')
    parser.add_argument('--registry-config', help='JSON对象：规范指标ID到触发级别数组；完整配置快照随触发记录保存')
    parser.add_argument('--watch', action='store_true', help='持续运行每周T1调度；关闭进程即停止')
    parser.add_argument('--first-due', help='固定首个触发时间，带时区ISO格式；重启沿用相同值')
    parser.add_argument('--interval-days', type=int, default=7)
    parser.add_argument('--enforce-ci', action='store_true', help='T0按门禁结果设置进程退出码；观测/不可测不通过')
    args = parser.parse_args()
    if args.enforce_ci and (args.level != 'T0' or args.watch):
        parser.error('--enforce-ci只用于单次T0')
    registry = default_registry()
    store = ResultStore(args.store)
    if args.registry_config:
        from pathlib import Path
        try:
            registry = registry.configure(json.loads(Path(args.registry_config).read_text(encoding='utf-8')))
        except (OSError, ValueError, TypeError):
            parser.error('注册表配置无效，T0不允许语义模型指标')
    if args.watch:
        try:
            first = datetime.fromisoformat(args.first_due)
            if first.tzinfo is None or args.level != 'T1' or args.interval_days < 1:
                raise ValueError
        except (TypeError, ValueError):
            parser.error('--watch须使用T1、有效--first-due和正数周期')
        scheduler = TriggerScheduler(registry, store)
        def execute(_):
            identifier = args.event_id + '-' + uuid4().hex
            result = run_registered_batch(demo_plan(identifier), DemoClient(), registry=registry,
                store=store, level='T1', event_id=identifier, check_isolation=synthetic_only)
            print(json.dumps({'batch_id': result.batch_id, 'status': result.status}), flush=True)
            return result
        try:
            while True:
                scheduler.tick(args.event_id, first, datetime.now(timezone.utc), execute,
                               interval_days=args.interval_days)
                sleep(30)
        except KeyboardInterrupt:
            return
    result = run_registered_batch(
        demo_plan('registered-' + args.event_id), DemoClient(), registry=registry,
        store=store, level=args.level, event_id=args.event_id,
        check_isolation=synthetic_only,
    )
    print(json.dumps({'deduplicated': result is None, 'run': asdict(result) if result else None,
                      'ci': ci_gate(result.results) if result and args.level == 'T0' else None},
                     ensure_ascii=False, allow_nan=False, indent=2))
    if args.enforce_ci:
        raise SystemExit(ci_gate(result.results)['exit_code'] if result else 1)


if __name__ == '__main__':
    main()
