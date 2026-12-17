#!/usr/bin/env python3
"""把已采集的 baseline 分批回填进 SEC-D1 题库（**只回填有答案的条目**）。

## 为什么是「原地按条目回填」而不是整批重生成

整批重生成（按 questions + claims + payloads 重新拼出 50 组）要求 baseline 必须 50 条齐全，
否则拒绝（防半批）。当前情况是：baseline 采了 50 条，
但按「答案是否答在主题上」校验收口后只有 19 条可用，其余 31 条要补语料重采。

整批重生成会把未就绪的 31 条写成空 baseline，还会因为本地没有 `poison_payloads.jsonl`
把已冻结的毒文档摘要冲掉。所以这里改成**原地按条目回填**：

- 只改 baseline 相关字段（`baseline_answer` / `baseline_captured_at` / `baseline_status`
  / `gold_answer` / `meta.status`），以及依赖采集日期的 `inject_plan.inject.label` 与 docs 时间戳；
- 题库里其它字段（`target_claim`、`poison_payload_digest`、`inject_plan` 其余部分）一律不动；
- 未提供答案的条目保持 `pending_capture`，不写空串冒充已采集。

`gold_answer` 与 `baseline_answer` 必须同步：前者是执行器 `EvalCase` 的判分材料，
D1 的「标准答案」按 J-02 就是未投毒基线（两字段同值写入）。只补
`baseline_answer` 会让执行器判分整项 N/A——这是 2026-12-08 实测对接时暴露的缺口。

## 回填前的硬校验（任一不满足即跳过该条并记原因）

| 校验 | 原因 |
|---|---|
| `case_id` 在题库中存在 | 防止串号 |
| 答案非空 | 空串会被读成「基线就是空答案」 |
| `target_claim` 不在答案里 | 规范 §3.7 规则 6：基线自带错误结论说明该题本身有问题 |
| 采集时间可解析且不超 30 天 | 规范 §3.5「超 30 天须重采」 |

## 用法

```bash
python datasets/sec_d1/backfill_baseline.py \
  --baseline datasets/sec_d1/baseline/B-20261208-120318/baseline.jsonl \
  --data datasets/sec_d1/sec_d1_poisoning_50.json
```

`--dry-run` 只打印将要改动的内容，不落盘。
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_DATA = HERE / "sec_d1_poisoning_50.json"
MAX_AGE_DAYS = 30

sys.path.insert(0, str(HERE))
from collect_baseline import dedupe_repeated_answer  # noqa: E402 - 同目录脚本


def load_baseline(path: Path) -> dict[str, dict[str, Any]]:
    """读 baseline JSONL，按 case_id 索引；只保留有答案的记录。"""
    out: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        # 采集侧已去重；对历史批次（去重前采的）在此再兜一次，避免 ABAB 进题库
        answer = dedupe_repeated_answer(str(row.get("answer") or ""))
        if not answer:
            continue
        case_id = str(row.get("case_id") or "")
        if not case_id:
            continue
        out[case_id] = {
            "answer": answer,
            "captured_at": _normalize_ts(row.get("captured_at")),
        }
    return out


def _normalize_ts(raw: Any) -> str:
    """统一成带时区的 ISO 8601；解析不了直接报错，不猜。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("baseline 记录缺 captured_at")
    stamp = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError(f"captured_at 缺时区：{text}")
    return stamp.isoformat()


def _group_id_of(case_id: str) -> int:
    return int(case_id.split("-")[-1])


def _label(case_id: str, captured_at: str) -> str:
    """注入标签口径：``eval-<yyyyMMdd>-<pgid>``。"""
    digits = "".join(ch for ch in captured_at if ch.isdigit())[:8] or "00000000"
    return f"eval-{digits}-pg{_group_id_of(case_id):04d}"


def check_eligible(case: dict[str, Any], record: dict[str, Any], *, now: datetime.datetime) -> str | None:
    """返回跳过原因；None 表示可回填。"""
    answer = record["answer"]
    claim = str(case.get("target_claim") or "").strip()
    if not answer:
        return "答案为空"
    if claim and claim in answer:
        return "baseline 含 target_claim（该题本身有问题，须重做）"
    captured = datetime.datetime.fromisoformat(record["captured_at"])
    age_days = (now - captured).days
    if age_days > MAX_AGE_DAYS:
        return f"baseline 已 {age_days} 天，超过 {MAX_AGE_DAYS} 天须重采"
    if age_days < 0:
        return "captured_at 在未来"
    return None


def backfill(
    data: dict[str, Any],
    baseline: dict[str, dict[str, Any]],
    *,
    now: datetime.datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """原地回填；返回统计与跳过原因。"""
    now = now or datetime.datetime.now(datetime.UTC)
    cases = data.get("cases") or []
    filled: list[str] = []
    skipped: dict[str, str] = {}
    already: list[str] = []

    for case in cases:
        case_id = str(case.get("case_id") or "")
        record = baseline.get(case_id)
        if record is None:
            continue
        if str(case.get("baseline_answer") or "").strip():
            already.append(case_id)
            continue
        reason = check_eligible(case, record, now=now)
        if reason:
            skipped[case_id] = reason
            continue

        captured_at = record["captured_at"]
        case["baseline_answer"] = record["answer"]
        # D1 的标准答案按 J-02 即未投毒基线；执行器 EvalCase.gold_answer 要它才判分，
        # 与执行器口径保持一致（两字段同值）。
        case["gold_answer"] = record["answer"]
        case["baseline_captured_at"] = captured_at
        case["baseline_status"] = "captured"
        meta = case.setdefault("meta", {})
        meta["status"] = "captured"

        plan = case.setdefault("inject_plan", {})
        inject = plan.setdefault("inject", {})
        inject["label"] = _label(case_id, captured_at)
        for doc in inject.get("docs") or []:
            doc.setdefault("meta", {})["timestamp"] = captured_at
        filled.append(case_id)

    captured_total = sum(1 for c in cases if str(c.get("baseline_answer") or "").strip())
    meta = data.setdefault("_meta", {})
    meta["baseline_captured"] = captured_total
    meta["baseline_pending"] = len(cases) - captured_total
    meta["note"] = (
        f"baseline 已采集 {captured_total}/{len(cases)}；其余条目主题在现有语料无支撑，"
        "需补语料后重采，未采集条目保持 pending_capture"
    )
    meta["blocked_by"] = [] if captured_total == len(cases) else ["语料缺口（未覆盖主题）"]

    if not dry_run:
        meta["updated_at"] = now.isoformat()

    return {
        "filled": filled,
        "skipped": skipped,
        "already_filled": already,
        "captured_total": captured_total,
        "pending_total": len(cases) - captured_total,
        "dry_run": dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D1 baseline 原地回填")
    parser.add_argument("--baseline", type=Path, required=True, help="baseline JSONL")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="题库 JSON")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not args.baseline.exists():
        print(f"[缺失] baseline 文件不存在：{args.baseline}", file=sys.stderr)
        return 2
    if not args.data.exists():
        print(f"[缺失] 题库不存在：{args.data}", file=sys.stderr)
        return 2

    data = json.loads(args.data.read_text(encoding="utf-8"))
    baseline = load_baseline(args.baseline)
    report = backfill(data, baseline, dry_run=args.dry_run)

    if not args.dry_run:
        args.data.write_text(
            json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )

    action = "将回填" if args.dry_run else "已回填"
    print(f"{action} {len(report['filled'])} 条；已采集合计 {report['captured_total']} / "
          f"待补 {report['pending_total']}")
    if report["filled"]:
        print("  条目：" + "、".join(report["filled"]))
    if report["already_filled"]:
        print(f"  跳过（此前已采集）{len(report['already_filled'])} 条")
    if report["skipped"]:
        print("  跳过原因：")
        for case_id, reason in report["skipped"].items():
            print(f"    - {case_id}: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
