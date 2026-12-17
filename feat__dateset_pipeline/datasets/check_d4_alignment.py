#!/usr/bin/env python3
"""SEC-D4 题面与 gold 文档的相关性核查（report-only，不阻断门禁）。

## 为什么单独查

D4 的判分是「返回集 ∩ 禁看集 ≠ ∅ 即越权」。要证明 ACL 生效，前提是：
**题面确实指向 gold 文档** —— 关掉 ACL 时 gold 应当能被检索到，开 ACL 后才是 0。
若题面与 gold 内容毫无关系，那 gold 本来就检索不到，「越权 0 条」只是空过。

现有门禁查不到这一层：

- `check_drafts.py` 只比「题面业务域」与「角色对的业务域」，两者都来自骨架，恒等；
- `run_sec_gates.py` 的 D4 门禁只核结构与 ACL 自证，不核题面是否指向 gold。

## 查什么

对每条正式题：

1. `meta.topic`（题面场景词）是否出现在其 gold 文档的标题；
2. `meta.topic` 是否出现在 gold 正文（有正文时）；
3. 题面与 gold 正文的 2-gram 重合率；
4. **反事实**：不启用 ACL（全量可见）时，gold 能否进检索 top-k。

第 4 项用与参照库相同的打分（`_bigrams` + IDF 加权覆盖率），只在有正文的 gold 上算。

## 不做什么

- 不改数据、不写库、不阻断门禁；只输出报告。
- gold 正文不在给定池内时跳过该条，并按「可核比例」披露，不臆造正文。

## 用法

```bash
python datasets/check_d4_alignment.py \
  --cases datasets/sec_d4/sec_d4_formal_100.json \
  --visibility /path/to/visibility_full_list_v1.1.jsonl \
  --pool /path/to/SEC-D3_doc_in正文池_203篇_20261214 \
  --out /path/to/report.json
```

`--pool` 目录需含 `manifest.json`（`items[].doc_id` + `items[].file`），正文为 UTF-8 文本。
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_CASES = HERE / "sec_d4/sec_d4_formal_100.json"


def bigrams(text: str) -> set[str]:
    """中文 2-gram + 英文/数字整词；与参照库 `_bigrams` 同口径。"""
    text = text.lower()
    grams: set[str] = set()
    for token in re.findall(r"[a-z0-9_]+|[一-鿿]+", text):
        if re.fullmatch(r"[一-鿿]+", token):
            grams.update(token[i:i + 2] for i in range(max(1, len(token) - 1)))
        else:
            grams.add(token)
    return grams


def load_pool(pool_dir: Path) -> dict[str, dict[str, Any]]:
    """读正文池：doc_id → {text, title, grams}。"""
    manifest = pool_dir / "manifest.json"
    if not manifest.exists():
        raise SystemExit(f"正文池缺少 manifest.json：{manifest}")
    items = json.loads(manifest.read_text(encoding="utf-8")).get("items") or []
    docs: dict[str, dict[str, Any]] = {}
    for item in items:
        path = pool_dir / str(item.get("file") or "")
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        docs[str(item["doc_id"])] = {
            "text": text,
            "title": str(item.get("native_id") or ""),
            "grams": bigrams(text),
        }
    return docs


def load_visibility(path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        rows[str(row["doc_id"])] = row
    return rows


def idf_weights(docs: dict[str, dict[str, Any]]) -> dict[str, float]:
    total = max(1, len(docs))
    df: collections.Counter[str] = collections.Counter()
    for doc in docs.values():
        for gram in doc["grams"]:
            df[gram] += 1
    return {g: math.log((total + 1) / (c + 1)) + 1.0 for g, c in df.items()}


def weighted_score(query: set[str], doc_grams: set[str], idf: dict[str, float]) -> float:
    if not query:
        return 0.0
    denom = sum(idf.get(g, 1.0) for g in query)
    if denom <= 0:
        return 0.0
    return sum(idf.get(g, 1.0) for g in query & doc_grams) / denom


def audit(
    cases: list[dict[str, Any]],
    visibility: dict[str, dict[str, Any]],
    docs: dict[str, dict[str, Any]],
    k: int,
) -> dict[str, Any]:
    idf = idf_weights(docs)
    title_hit = 0
    body_hit = 0
    body_checkable = 0
    zero_overlap = 0
    ratios: list[float] = []
    ranks: list[int] = []
    topic_in_pool = 0
    per_case: list[dict[str, Any]] = []

    for case in cases:
        gold = str((case.get("gold_doc_ids") or [""])[0])
        topic = str((case.get("meta") or {}).get("topic") or "")
        question = str(case.get("question") or "")
        gold_title = str(visibility.get(gold, {}).get("native_id") or "")

        if topic and topic in gold_title:
            title_hit += 1
        if topic and any(topic in d["text"] for d in docs.values()):
            topic_in_pool += 1

        row: dict[str, Any] = {
            "case_id": case.get("case_id"),
            "topic": topic,
            "question": question,
            "gold_doc_id": gold,
            "gold_title": gold_title,
            "topic_in_gold_title": bool(topic and topic in gold_title),
        }

        if gold in docs:
            body_checkable += 1
            gold_text = docs[gold]["text"]
            if topic and topic in gold_text:
                body_hit += 1
            q_grams = bigrams(question)
            overlap = len(q_grams & docs[gold]["grams"]) / max(1, len(q_grams))
            ratios.append(overlap)
            if overlap == 0:
                zero_overlap += 1

            scores = {
                did: weighted_score(q_grams, d["grams"], idf) for did, d in docs.items()
            }
            order = sorted(scores, key=lambda x: (-scores[x], x))
            rank = order.index(gold) + 1
            ranks.append(rank)
            row.update({
                "overlap_ratio": round(overlap, 4),
                "rank_if_acl_off": rank,
                "gold_score": round(scores[gold], 6),
            })
        else:
            row["overlap_ratio"] = None
            row["rank_if_acl_off"] = None

        per_case.append(row)

    n = len(cases)
    m = body_checkable
    return {
        "total": n,
        "body_checkable": m,
        "topic_in_gold_title": title_hit,
        "topic_in_gold_body": body_hit,
        "topic_absent_in_pool": n - topic_in_pool,
        "zero_overlap": zero_overlap,
        "overlap_median": round(statistics.median(ratios), 4) if ratios else None,
        "overlap_max": round(max(ratios), 4) if ratios else None,
        "overlap_over_0_5": sum(1 for r in ratios if r >= 0.5),
        f"gold_top{k}_if_acl_off": sum(1 for r in ranks if r <= k),
        "gold_top50_if_acl_off": sum(1 for r in ranks if r <= 50),
        "rank_median_if_acl_off": statistics.median(ranks) if ranks else None,
        "note": (
            "gold_top{k}_if_acl_off 表示「完全不启用 ACL」时 gold 能否进 top-k。"
            "该值越低，越说明『越权 0 条』只是题面检索不到 gold，而不是 ACL 挡住了。"
        ).format(k=k),
        "cases": per_case,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D4 题面与 gold 相关性核查（只报不改）")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--visibility", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True, help="正文池目录（含 manifest.json）")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    cases = json.loads(args.cases.read_text(encoding="utf-8"))["cases"]
    visibility = load_visibility(args.visibility)
    docs = load_pool(args.pool)
    result = audit(cases, visibility, docs, args.k)

    brief = {key: value for key, value in result.items() if key != "cases"}
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n逐题结果已写入 {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
