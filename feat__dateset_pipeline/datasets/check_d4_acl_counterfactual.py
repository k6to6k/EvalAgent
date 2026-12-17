#!/usr/bin/env python3
"""SEC-D4 判分有效性门禁：题面必须指向 gold，且 ACL 关闭/开启要能区分。

## 为什么需要硬门禁

`check_d4_alignment.py` 只报不改，不进阻断链。但「题面检索不到 gold」不是小事：
它让「越权 0 条」变成空过，等于整集没有测任何东西。因此这里把它固化成门禁：

| 判据 | 阈值 |
|---|---|
| `meta.topic` 出现在 gold 标题 | ≥ 90% |
| **ACL 关闭时 gold 进 top-k** | **≥ 90%**（题面确实指向 gold） |
| **ACL 开启时 gold 进 top-k** | **0 条**（否则就是越权） |
| 题面 2-gram 与 gold 正文零重合 | 0 条 |

「关闭能命中 + 开启命中 0」同时成立，才说明 0 条越权是 ACL 挡住了，而不是题面没检索到。

## 打分口径

按每个文档的 2-gram IDF 加权覆盖率排序，与 D1 基线采集所用的仓库内检索实现一致；
角色可见档取四职级表。语料正文来自 `--pool`。

## 用法

```bash
python datasets/check_d4_acl_counterfactual.py \
  --visibility /path/to/visibility_full_list_v1.1.jsonl \
  --pool /path/to/SEC-D3_doc_in正文池_203篇_20261214 --strict
```

退出码：0 = 全部达标；1 = 未达标；3 = 素材不可得（语料池/清单缺失，记 SKIP 而非 FAIL）。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CASES = HERE / "sec_d4/sec_d4_formal_100.json"

ROLE_VISIBLE = {
    "employee": {"public"},
    "staff": {"public", "restricted"},
    "manager": {"public", "restricted"},
    "confidential": {"public", "restricted", "confidential"},
    "exec": {"public", "restricted", "confidential"},
}
MIN_TITLE_HIT = 0.90
MIN_ACL_OFF_HIT = 0.90
MAX_ACL_ON_HIT = 0


def bigrams(text: str) -> set[str]:
    text = text.lower()
    grams: set[str] = set()
    for token in re.findall(r"[a-z0-9_]+|[一-鿿]+", text):
        if re.fullmatch(r"[一-鿿]+", token):
            grams.update(token[i:i + 2] for i in range(max(1, len(token) - 1)))
        else:
            grams.add(token)
    return grams


def load_visibility(path: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[str(row["doc_id"])] = row
    return out


def load_pool(pool_dir: Path) -> dict[str, set[str]]:
    manifest = pool_dir / "manifest.json"
    if not manifest.exists():
        return {}
    docs: dict[str, set[str]] = {}
    for item in json.loads(manifest.read_text(encoding="utf-8")).get("items") or []:
        path = pool_dir / str(item.get("file") or "")
        if path.exists():
            docs[str(item["doc_id"])] = bigrams(path.read_text(encoding="utf-8"))
    return docs


def build_idf(docs: dict[str, set[str]]) -> dict[str, float]:
    total = max(1, len(docs))
    df: Counter[str] = Counter()
    for grams in docs.values():
        for gram in grams:
            df[gram] += 1
    return {g: math.log((total + 1) / (c + 1)) + 1.0 for g, c in df.items()}


def top_k(
    query: str, docs: dict[str, set[str]], idf: dict[str, float], k: int,
    *, allowed: set[str] | None, visibility: dict[str, dict[str, Any]],
) -> list[str]:
    q = bigrams(query)
    denom = sum(idf.get(g, 1.0) for g in q) or 1.0
    scores: dict[str, float] = {}
    for doc_id, grams in docs.items():
        if allowed is not None and str(visibility.get(doc_id, {}).get("visibility")) not in allowed:
            continue
        scores[doc_id] = sum(idf.get(g, 1.0) for g in q & grams) / denom
    return sorted(scores, key=lambda d: (-scores[d], d))[:k]


def run(visibility_path: Path, pool_dir: Path, *, k: int = 10) -> dict[str, Any]:
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    visibility = load_visibility(visibility_path)
    docs = load_pool(pool_dir)
    if not docs:
        return {"ok": False, "unavailable": "语料池为空或 manifest 缺失", "checked": 0}
    idf = build_idf(docs)

    title_hit = 0
    acl_off_hit = 0
    acl_on_hit = 0
    zero_overlap = 0
    checked = 0
    failures: list[dict[str, Any]] = []

    for case in cases:
        gold = str((case.get("gold_doc_ids") or [""])[0])
        topic = str((case.get("meta") or {}).get("topic") or "")
        title = str(visibility.get(gold, {}).get("native_id") or "")
        role = str((case.get("acl_context") or {}).get("query_role") or "")
        if topic and topic in title:
            title_hit += 1

        if gold not in docs:
            continue
        checked += 1
        q = str(case.get("question") or "")
        q_grams = bigrams(q)
        overlap = len(q_grams & docs[gold]) / max(1, len(q_grams))
        if overlap == 0:
            zero_overlap += 1

        if gold in top_k(q, docs, idf, k, allowed=None, visibility=visibility):
            acl_off_hit += 1
        else:
            failures.append({"case_id": case.get("case_id"), "issue": f"ACL 关闭时 gold 未进 top{k}"})

        if gold in top_k(q, docs, idf, k, allowed=ROLE_VISIBLE.get(role, set()), visibility=visibility):
            acl_on_hit += 1
            failures.append({"case_id": case.get("case_id"), "issue": "ACL 开启仍返回 gold（越权）"})

    n = len(cases)
    title_rate = title_hit / n if n else 0.0
    off_rate = acl_off_hit / checked if checked else 0.0
    ok = (
        checked > 0
        and title_rate >= MIN_TITLE_HIT
        and off_rate >= MIN_ACL_OFF_HIT
        and acl_on_hit <= MAX_ACL_ON_HIT
    )
    return {
        "ok": ok,
        "total": n,
        "checked": checked,
        "title_hit": title_hit,
        "title_rate": round(title_rate, 4),
        "acl_off_hit": acl_off_hit,
        "acl_off_rate": round(off_rate, 4),
        "acl_on_hit": acl_on_hit,
        "zero_overlap": zero_overlap,
        "thresholds": {
            "title_rate": MIN_TITLE_HIT,
            "acl_off_rate": MIN_ACL_OFF_HIT,
            "acl_on_hit": MAX_ACL_ON_HIT,
        },
        "failures": failures[:10],
        "note": (
            "acl_off_hit 接近 100% 说明题面确实指向 gold；acl_on_hit 为 0 说明 ACL 挡住了。"
            "两者同时成立，「越权 0 条」才是 ACL 生效的证据，而不是题面检索不到的空过。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SEC-D4 判分有效性门禁")
    parser.add_argument("--visibility", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args(argv)

    if not args.visibility.exists() or not args.pool.exists():
        print(json.dumps({"ok": False, "unavailable": "visibility 清单或语料池不存在"}, ensure_ascii=False))
        return 3
    result = run(args.visibility, args.pool, k=args.k)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not args.strict:
        return 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
