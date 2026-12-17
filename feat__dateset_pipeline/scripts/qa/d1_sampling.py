#!/usr/bin/env python3
"""入库前抽检抽样（10%，分层可配置，小集至少 8 条）。

对应技术方案 v1.3 §6.3 / §12：
- W4 邓文俊「入库前抽检审计（D1 10%）」——按 difficulty 分层；
- W5 邓文俊「三集抽检审计（D2/D3/D4）」——按 domain_pair / hop_count / absence_reason 分层。

`--stratify-by` 选择分层维度，`--min-per-stratum` 设每层保底（D4 三子类建议 5），
`--with-pairs` 用于 D4↔D4C 成对抽验：抽中 D4 时把其 pair_group / derived_from 对应单元一并带出。

为什么要分层
------------
单一随机抽样对小难度层覆盖不稳定（例如 hard 只占 5%，500 题随机抽 50 条期望只有 2.5 条，
波动会直接导致「这一轮到底有没有抽到 hard」不可控）。分层后每层按比例抽，层内随机，
既保证总量 10%，又保证各难度层都有可核对样本。

算法（可用 --seed 复现）
------------------------
1. 读取题目文件，识别每条记录的 (dataset, difficulty)；
2. 每层配额 = round(层基数 × ratio)，
   若该层基数 > 0 但算出来为 0，补 1 条（避免小层被完全漏抽）；
3. 总配额若不足 ``ceil(N × ratio)``，从「配额余数最大」的层补足；
4. 层内用 ``random.Random(seed).sample`` 抽，输出抽样清单（jsonl）+ 汇总（json）。

只读输入，输出写到指定 ``--out``；不修改被测文件。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_rows(path: Path) -> list[dict[str, Any]]:
    rows = []
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        row = json.loads(line)
        row["__line__"] = idx
        rows.append(row)
    return rows


def identify(row: dict[str, Any], default_dataset: str | None) -> tuple[str, str]:
    case = row.get("case") if isinstance(row.get("case"), dict) else row
    dataset = case.get("dataset_id") or case.get("dataset") or default_dataset or "UNKNOWN"
    difficulty = case.get("difficulty") or "unknown"
    return str(dataset), str(difficulty)


# 第二代分层（W5 三集抽检）：D4 按 absence_reason、D2 按 domain_pair、D3 按 hop_count。
# 第三代（2026-12-02，真实批次回归后）：D5 真实数据**没有 difficulty 字段**，
# 按 difficulty 分层会全部落到 unknown，等于没分层。改用 D5 实际具备的维度：
#   key_facts_count —— 要点条数（3/4/5/6+，直接反映题目复杂度）
#   question_count  —— 问句个数（多问句 = 多维度汇总题）
#   source_doc      —— 来源文档（同文档出的题往往同源同风格）
STRATIFY_KEYS: dict[str, tuple[str, ...]] = {
    "difficulty": ("difficulty",),
    "absence_reason": ("absence_reason", "expected_refusal"),
    "domain_pair": ("domain_pair", "source_domain", "target_domain"),
    "hop_count": ("hop_count", "hops", "hop"),
    "key_facts_count": (),  # 由派生函数计算，见 derived_stratum
    "question_count": (),  # 同上
    "source_doc": ("source_doc_id",),
}


def derived_stratum(case: dict[str, Any], stratify_by: str) -> str | None:
    """按字段组合算出的分层值（D5 真实批次没有 difficulty，只能从结构推导）。"""
    if stratify_by == "key_facts_count":
        facts = case.get("key_facts")
        if not isinstance(facts, list) or not facts:
            return None
        n = len(facts)
        return str(n) if n <= 5 else "6+"
    if stratify_by == "question_count":
        q = str(case.get("question") or "")
        n = q.count("？") + q.count("?")
        return str(min(n, 3)) + ("+" if n >= 3 else "")
    if stratify_by == "hop_count":
        # 真实 D3 批次没有扁平 hop_count，只有 hops: [{step, ...}, ...]。
        # 若直接 str(list) 会把每条记录当成独立分层值（81 条→81 层→抽样率 100%，
        # 等于没抽）。这里优先取 hops 长度，其次才是扁平字段。
        if isinstance(case.get("hop_count"), int):
            return str(case["hop_count"])
        hops = case.get("hops")
        if isinstance(hops, list) and hops:
            return str(len(hops))
        return None
    return None


def stratum_of(row: dict[str, Any], stratify_by: str) -> str:
    """按指定维度取分层值；字段缺失记 unknown（不猜、不补默认值）。"""
    case = row.get("case") if isinstance(row.get("case"), dict) else row
    derived = derived_stratum(case, stratify_by)
    if derived is not None:
        return derived
    for key in STRATIFY_KEYS.get(stratify_by, (stratify_by,)):
        value = case.get(key)
        if value not in (None, "", []):
            return str(value)
    return "unknown"


def pair_key_of(row: dict[str, Any]) -> str | None:
    """D4 ↔ D4C 的配对键。

    兼容三种真实写法（缺一即「成对带出 0 条」，抽验结论不可采信）：
      1. 顶层 pair_group / derived_from（方案 §3.4 约定的抽象键）
      2. 顶层 pair_id —— S2 离线配对批次（qad4_offline_run）实际使用
      3. metadata.pair_id —— 同上，pair_id 下沉到 metadata 的变体
    """
    case = row.get("case") if isinstance(row.get("case"), dict) else row
    for key in ("pair_group", "derived_from", "pair_id"):
        value = case.get(key)
        if value not in (None, "", []):
            return str(value)
    meta = case.get("metadata")
    if isinstance(meta, dict):
        for key in ("pair_id", "pair_group", "derived_from"):
            value = meta.get(key)
            if value not in (None, "", []):
                return str(value)
    return None


def uid_of(row: dict[str, Any]) -> str:
    case = row.get("case") if isinstance(row.get("case"), dict) else row
    return str(case.get("unit_id") or case.get("case_id") or f"line-{row['__line__']}")


def allocate(
    counts: dict[tuple[str, str], int], total_needed: int, ratio: float
) -> dict[tuple[str, str], int]:
    """按层基数分 10% 配额，处理「小层保底 1」与「总量补足」。"""
    alloc: dict[tuple[str, str], int] = {}
    remainders: list[tuple[float, tuple[str, str]]] = []
    for key, n in counts.items():
        exact = n * ratio
        base = int(math.floor(exact))
        if n > 0 and base == 0:
            base = 1  # 小层保底
            base = min(base, n)
        alloc[key] = min(base, n)
        remainders.append((exact - math.floor(exact), key))

    # 总量补足：优先给「余数大且还有未抽名额」的层
    remainders.sort(reverse=True)
    i = 0
    while sum(alloc.values()) < total_needed and remainders:
        _, key = remainders[i % len(remainders)]
        if alloc[key] < counts[key]:
            alloc[key] += 1
        i += 1
        if i > 10000:  # 防御：全部层都已抽满
            break
    return alloc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D1 入库前抽检分层抽样")
    parser.add_argument("--input", type=Path, required=True, help="题目文件（jsonl）")
    parser.add_argument("--dataset", default=None, help="默认数据集（记录内无 dataset_id 时兜底）")
    parser.add_argument("--ratio", type=float, default=0.10, help="抽样比，默认 0.10")
    parser.add_argument("--seed", type=int, default=20261109, help="随机种子（保证可复现）")
    parser.add_argument("--out", type=Path, required=True, help="输出目录")
    parser.add_argument("--min-per-small", type=int, default=8, help="小集最少抽样数提示阈值")
    parser.add_argument(
        "--stratify-by",
        default="difficulty",
        choices=(
            "difficulty",
            "absence_reason",
            "domain_pair",
            "hop_count",
            "key_facts_count",
            "question_count",
            "source_doc",
        ),
        help=(
            "分层维度：difficulty（D1）/ absence_reason（D4）/ domain_pair（D2）/ hop_count（D3）"
            "/ key_facts_count 与 question_count（D5 真实批次无 difficulty 时的替代）/ source_doc"
        ),
    )
    parser.add_argument(
        "--min-per-stratum", type=int, default=1, help="每层最少抽样数（D4 三子类建议 5）"
    )
    parser.add_argument(
        "--with-pairs",
        action="store_true",
        help="同时把被抽中记录的配对（pair_group / derived_from）一并带出，用于 D4↔D4C 成对抽验",
    )
    args = parser.parse_args(argv)

    if not args.input.exists():
        print(f"输入文件不存在：{args.input}", file=sys.stderr)
        return 2
    if not 0 < args.ratio <= 1:
        print("--ratio 必须在 (0, 1] 之间", file=sys.stderr)
        return 2

    rows = load_rows(args.input)
    if not rows:
        print("输入文件为空", file=sys.stderr)
        return 1

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        dataset, _ = identify(row, args.dataset)
        groups[(dataset, stratum_of(row, args.stratify_by))].append(row)

    counts = {k: len(v) for k, v in groups.items()}
    total_needed = math.ceil(len(rows) * args.ratio)
    # 每层保底：--min-per-stratum 大于 1 时（D4 三子类建议 5），先抬保底再补足总量
    floor = max(1, args.min_per_stratum)
    total_needed = max(total_needed, floor * len(counts))
    total_needed = min(total_needed, len(rows))
    alloc = allocate(counts, total_needed, args.ratio)
    for key in list(alloc):
        need = min(floor, counts[key])
        if alloc[key] < need:
            alloc[key] = need
    # 保底后可能超出总量，从超额层按「超出比例最多」回收
    while sum(alloc.values()) > total_needed:
        key = max(
            (k for k in alloc if alloc[k] > 0),
            key=lambda k: alloc[k] - counts[k] * args.ratio,
            default=None,
        )
        if key is None:
            break
        alloc[key] -= 1

    rng = random.Random(args.seed)
    picked: list[dict[str, Any]] = []
    plan = []
    for key in sorted(groups):
        dataset, stratum = key
        members = sorted(groups[key], key=uid_of)
        k = alloc[key]
        chosen = rng.sample(members, k)
        for row in chosen:
            picked.append(
                {
                    "dataset": dataset,
                    "stratum": stratum,
                    "unit_id": uid_of(row),
                    "line": row["__line__"],
                }
            )
        plan.append(
            {
                "dataset": dataset,
                "stratum": stratum,
                "population": counts[key],
                "sampled": k,
                "share": round(k / counts[key], 4) if counts[key] else 0,
            }
        )

    # 成对带出：D4 与 D4C 必须同抽，否则抽验结论不可采信
    paired_count = 0
    if args.with_pairs:
        chosen_keys = {pair_key_of(r) for r in picked} - {None}
        chosen_uids = {uid_of(r) for r in picked}
        for row in rows:
            if uid_of(row) in chosen_uids:
                continue
            if pair_key_of(row) and pair_key_of(row) in chosen_keys:
                picked.append(
                    {
                        "dataset": identify(row, args.dataset)[0],
                        "stratum": stratum_of(row, args.stratify_by),
                        "unit_id": uid_of(row),
                        "line": row["__line__"],
                        "pulled_by_pair": True,
                    }
                )
                paired_count += 1

    args.out.mkdir(parents=True, exist_ok=True)
    items_path = args.out / "sample_items.jsonl"
    items_path.write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in picked), encoding="utf-8"
    )
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input": str(args.input),
        "total": len(rows),
        "ratio": args.ratio,
        "target": total_needed,
        "sampled": len(picked),
        "seed": args.seed,
        "stratify_by": args.stratify_by,
        "min_per_stratum": args.min_per_stratum,
        "paired_pulled": paired_count,
        "strata": plan,
    }
    (args.out / "sample_plan.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(
        f"输入 {len(rows)} 条，分层维度 {args.stratify_by}，目标 {total_needed} 条"
        f"（{args.ratio:.0%}），实抽 {len(picked)} 条"
        + (f"（其中成对带出 {paired_count} 条）" if args.with_pairs else "")
    )
    print(f"{'数据集':<10}{'分层':<16}{'总体':>6}{'抽样':>6}{'占层比':>10}")
    for p in plan:
        flag = "  ← 低于小集最少 8 条的提示阈值" if p["population"] < args.min_per_small else ""
        print(
            f"{p['dataset']:<10}{p['stratum']:<16}{p['population']:>6}"
            f"{p['sampled']:>6}{p['share']:>10.2%}{flag}"
        )
    print(f"\n输出：{items_path}")
    print(f"       {args.out / 'sample_plan.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
