"""批量跑全量测试并生成模块迭代评测报告。

用法：
    python scripts/iteration_report.py --out docs/迭代评测报告_2026-11-08.md
可选：
    --bench-before eval/benchmarks/adapters_....json
    --bench-after  eval/benchmarks/adapters_....json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import unittest
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.times: dict[str, float] = {}

    def startTest(self, test: unittest.TestCase) -> None:
        self._t0 = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        self.times[test.id()] = time.perf_counter() - getattr(self, "_t0", time.perf_counter())
        super().stopTest(test)


def _git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                       cwd=ROOT, text=True).strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def _load_bench(path: str | None) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8")).get("results", {})


def _bench_table(before: dict, after: dict) -> list[str]:
    rows = ["| 适配器 | 指标 | 优化前 p50/p95 | 优化后 p50/p95 | 变化 |",
            "|---|---|---|---|---|"]
    for name in sorted(set(before) | set(after)):
        for method in ("retrieve", "query"):
            a = (before.get(name) or {}).get(method)
            b = (after.get(name) or {}).get(method)
            if not a and not b:
                continue
            def fmt(x):
                return f"{x['p50_ms']}/{x['p95_ms']} ms" if x else "—"
            delta = "—"
            if a and b:
                d = (b["p50_ms"] - a["p50_ms"]) / a["p50_ms"] * 100 if a["p50_ms"] else 0
                delta = f"{d:+.1f}%"
            rows.append(f"| {name} | {method} | {fmt(a)} | {fmt(b)} | {delta} |")
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--bench-before", default="")
    ap.add_argument("--bench-after", default="")
    ap.add_argument("--pattern", default="test*.py")
    args = ap.parse_args(argv)

    started = time.perf_counter()
    suite = unittest.defaultTestLoader.discover("tests", pattern=args.pattern, top_level_dir=".")
    runner = unittest.TextTestRunner(verbosity=1, resultclass=TimedResult)
    result = runner.run(suite)
    total_s = time.perf_counter() - started

    by_mod: dict[str, dict] = defaultdict(lambda: {"n": 0, "fail": 0, "err": 0, "skip": 0, "s": 0.0})
    bad_ids = {t.id() for t, _ in result.failures} | {t.id() for t, _ in result.errors}
    skip_ids = {t.id() for t, _ in result.skipped}
    for tid, sec in result.times.items():
        mod = tid.rsplit(".", 1)[0]
        slot = by_mod[mod]
        slot["n"] += 1
        slot["s"] += sec
        if tid in bad_ids:
            slot["fail"] += 1
        if tid in skip_ids:
            slot["skip"] += 1

    lines = [
        "# 模块迭代评测报告",
        "",
        f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
        f"- 提交：`{_git_head()}`",
        f"- 全量用例：**{result.testsRun}** 条 · 失败 **{len(result.failures)}** · "
        f"错误 **{len(result.errors)}** · 跳过 **{len(result.skipped)}** · 总耗时 **{total_s:.1f}s**",
        "",
        "## 1. 测试结果（按模块）",
        "",
        "| 模块 | 用例 | 失败/错误 | 跳过 | 耗时 (s) |",
        "|---|---|---|---|---|",
    ]
    for mod in sorted(by_mod):
        s = by_mod[mod]
        lines.append(f"| `{mod}` | {s['n']} | {s['fail']} | {s['skip']} | {s['s']:.2f} |")

    before = _load_bench(args.bench_before)
    after = _load_bench(args.bench_after)
    lines += ["", "## 2. 适配器延迟", "",
              "本机回环，同一台机器、同一批 query；白盒/灰盒各 15 次、mock 各 30 次。", ""]
    lines += _bench_table(before, after)

    lines += [
        "",
        "## 3. 异常兜底",
        "",
        "| 场景 | 行为 | 用例 |",
        "|---|---|---|",
        "| 单题 retrieve 抛错 | 不中断整批，失败项记 `error`，指标只按成功项算 | `test_partial_failure_does_not_abort_batch` |",
        "| 失败率 > 20% | `usable=false`，CLI 退出码 2，报告显式标注不可用 | `test_high_failure_rate_is_unusable` |",
        "| 全部失败 | `all_failed`，不出指标 | `test_all_failed_has_no_metrics` |",
        "| 可重试错误 | 1/2/4s 退避，最多 3 次；耗尽后按失败项处理 | `tests.integration.test_faults` |",
        "| 不可重试错误 | 立即失败，不浪费重试 | `test_unretryable_code_fails_immediately` |",
        "| 协议形态错误 | `ProtocolViolation` + `defects`，不静默当空结果 | `test_bad_envelope_is_protocol_violation` |",
        "",
        "## 4. 已知问题",
        "",
        "- changelog 仍是进程内、重启清空；EvalAgent 归因前必须落盘。",
        "- `L1-04` 仍要求 score 降序，与新接口表“返回序列即排名”存在口径冲突。",
        "- `extraction` 仍 1004、`timeout_ms` 服务端不中断、`filters` 仍 1004。",
        "- 黑盒适配器 capability 仍以配置声明为准，未实际 GET。",
        "",
    ]
    text = "\n".join(lines) + "\n"
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"\n报告：{out}")
    print(text)
    return 0 if not result.failures and not result.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
