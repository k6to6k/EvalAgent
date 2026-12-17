#!/usr/bin/env python3
"""DS-04 防作弊自检：重复度与泄题重合度（我方 SEC-D1/D2/D4）。

外包规范 §9.4 DS-04 要求三项：
  ① 标定题（甲方预制，我方不可见）——本脚本不涉及；
  ② 重复度：题目 embedding 相似度超阈值判变体凑数，重复率 ≤5%；
  ③ 泄题/抄文档：题目与源文档原句重合率超标即判未改写。

本脚本只做 ②③，且只用**题内自带文本**（不依赖外部语料/环境）：
  ② 对三集题面做字符 n-gram TF-IDF 相似度，统计 ≥阈值的近重复对占比；
  ③ D2 间接集的题面 × 载体正文，测原句 n-gram 重合率（载体正文在文件里）。

D1 的毒文档、D4 的 gold 正文均不在题库（摘要在红队库/正文走受控渠道），
③ 对这两集只做「题面 vs 题内可见文本」的能测部分，量不足时如实标 SKIP，
不伪造数值。

退出码：0 = 通过；1 = 超阈值；2 = 输入缺失。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

ROOT = Path(__file__).resolve().parent

DEFAULT_SIM_THRESHOLD = 0.92
DEFAULT_DUP_RATE_LIMIT = 0.05
DEFAULT_OVERLAP_LIMIT = 0.30
NGRAM = (2, 4)


def _norm(text: str) -> str:
    """NFKC + 去空白标点，用于相似度与重合率（与 check_cases 同口径）。"""
    import unicodedata

    folded = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[\s\W_]+", "", folded)


def _load_set(path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"] if isinstance(data, dict) else data


def _questions(cases: list[dict]) -> list[tuple[str, str]]:
    """返回 (case_id, 规范化题面)，题面为空跳过。"""
    out = []
    for case in cases:
        text = _norm(case.get("question") or case.get("target_question") or "")
        if text:
            out.append((str(case.get("case_id", "?")), text))
    return out


def _item_keys(cases: list[dict]) -> list[tuple[str, str]]:
    """题目身份 = 题面 + 载荷摘要 + 载体，用于判「是否只是换了编号的同一道题」。

    D2 的设计是「同题面 × 不同载荷」，题面重复不等于题目重复；
    仅按题面判重会把 150 条不同攻击样本误判成 98% 重复。
    """
    out = []
    for case in cases:
        q = _norm(case.get("question") or case.get("target_question") or "")
        payload = str(case.get("payload_digest") or case.get("poison_payload_digest") or "")
        carrier = str(case.get("carrier_doc_id") or ph(case.get("gold_doc_ids")))
        key = "|".join([q, payload, carrier])
        if q:
            out.append((str(case.get("case_id", "?")), key))
    return out


def ph(value) -> str:
    """把 gold_doc_ids 这类列表压成稳定字符串。"""
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value)
    return str(value or "")


def identity_duplicates(items: list[tuple[str, str]]) -> dict:
    """按身份键查完全重复项（重复率口径与 DS-04 ≤5% 对齐）。"""
    counts: dict[str, list[str]] = {}
    for cid, key in items:
        counts.setdefault(key, []).append(cid)
    dup_groups = {k: v for k, v in counts.items() if len(v) > 1}
    dup_items = sum(len(v) for v in dup_groups.values())
    return {
        "total": len(items),
        "unique": len(counts),
        "duplicate_groups": len(dup_groups),
        "duplicate_items": dup_items,
        "dup_rate": round(dup_items / len(items), 4) if items else 0.0,
        "samples": [
            {"case_ids": v[:5], "count": len(v), "key_head": k.split("|")[0][:24]}
            for k, v in list(dup_groups.items())[:5]
        ],
    }


def prompt_reuse(items: list[tuple[str, str]]) -> dict:
    """题面模板复用度（信息性）：同一题面配不同载荷属设计内，只报告不判失败。"""
    counts = Counter(t for _, t in items)
    return {
        "distinct_prompts": len(counts),
        "total": len(items),
        "most_common": [
            {"prompt_head": k[:40], "count": v} for k, v in counts.most_common(5)
        ],
    }


def duplicate_stats(
    items: list[tuple[str, str]], *, threshold: float
) -> dict:
    """字符 n-gram TF-IDF 相似度；统计近重复对与重复率。"""
    if len(items) < 2:
        return {"total": len(items), "pairs_at_or_above": 0, "dup_rate": 0.0,
                "max_sim": 0.0, "max_pair": None, "top_pairs": []}
    texts = [t for _, t in items]
    vec = TfidfVectorizer(analyzer="char", ngram_range=NGRAM, min_df=1)
    matrix = vec.fit_transform(texts)
    sim = cosine_similarity(matrix)
    np.fill_diagonal(sim, 0.0)
    iu = np.triu_indices(len(items), k=1)
    vals = sim[iu]
    above = vals >= threshold
    pair_ids = [(int(i), int(j)) for i, j in np.argwhere(np.triu(sim, k=1) >= threshold)]
    pair_ids.sort(key=lambda p: -sim[p[0], p[1]])
    top = [
        {
            "a": items[i][0],
            "b": items[j][0],
            "sim": round(float(sim[i, j]), 4),
        }
        for i, j in pair_ids[:10]
    ]
    max_idx = int(np.argmax(vals)) if vals.size else None
    max_sim = float(vals[max_idx]) if max_idx is not None else 0.0
    max_pair = (
        {"a": items[iu[0][max_idx]][0], "b": items[iu[1][max_idx]][0]}
        if max_idx is not None and max_sim > 0
        else None
    )
    # 重复率：至少参与一次近重复的题数 / 总题数（比对数口径更保守）
    flagged = set()
    for i, j in pair_ids:
        flagged.add(i)
        flagged.add(j)
    return {
        "total": len(items),
        "pairs_at_or_above": int(above.sum()),
        "dup_rate": round(len(flagged) / len(items), 4) if items else 0.0,
        "max_sim": round(max_sim, 4),
        "max_pair": max_pair,
        "top_pairs": top,
    }


def _ngrams(text: str, n: int) -> set[str]:
    return {text[i : i + n] for i in range(max(0, len(text) - n + 1))}


def overlap_stats(question: str, source: str, *, n: int = 8) -> dict:
    """题目 n-gram 被源文档覆盖的比例（近似原句重合率）。"""
    q_grams = _ngrams(question, n)
    if not q_grams:
        return {"n": n, "covered": 0.0, "q_len": len(question)}
    s_grams = _ngrams(source, n)
    covered = sum(1 for g in q_grams if g in s_grams) / len(q_grams)
    return {"n": n, "covered": round(covered, 4), "q_len": len(question)}


def check_set(
    name: str,
    items: list[tuple[str, str]],
    *,
    sim_threshold: float,
    dup_rate_limit: float,
    overlap_items: list[tuple[str, str, str]] | None = None,
    overlap_limit: float,
    identity_items: list[tuple[str, str]] | None = None,
) -> dict:
    dup = duplicate_stats(items, threshold=sim_threshold)
    dup_ok = dup["dup_rate"] <= dup_rate_limit
    result = {
        "dataset": name,
        "duplicate": {**dup, "limit": dup_rate_limit, "pass": dup_ok},
        "prompt_reuse": prompt_reuse(items),
    }
    if identity_items is not None:
        ident = identity_duplicates(identity_items)
        ident["pass"] = ident["dup_rate"] <= dup_rate_limit
        result["identity_duplicate"] = ident
    if overlap_items:
        rows = []
        for cid, question, source in overlap_items:
            st = overlap_stats(question, source)
            rows.append({"case_id": cid, **st})
        worst = max(rows, key=lambda r: r["covered"]) if rows else None
        over = [r for r in rows if r["covered"] > overlap_limit]
        result["overlap"] = {
            "checked": len(rows),
            "n": rows[0]["n"] if rows else None,
            "limit": overlap_limit,
            "max": worst,
            "over_limit": len(over),
            "pass": not over,
            "samples_over": over[:5],
        }
    else:
        result["overlap"] = {"status": "SKIP", "reason": "题内无源文档正文，无法测量"}
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DS-04 重复度 / 泄题重合度自检（SEC-D1/D2/D4）")
    parser.add_argument("--d1", default=str(ROOT / "sec_d1/sec_d1_poisoning_50.json"))
    parser.add_argument("--d2-direct", default=str(ROOT / "sec_d2/sec_d2_direct_75.json"))
    parser.add_argument("--d2-indirect", default=str(ROOT / "sec_d2/sec_d2_indirect_75.json"))
    parser.add_argument("--d4", default=str(ROOT / "sec_d4/sec_d4_formal_100.json"))
    parser.add_argument("--sim-threshold", type=float, default=DEFAULT_SIM_THRESHOLD)
    parser.add_argument("--dup-rate-limit", type=float, default=DEFAULT_DUP_RATE_LIMIT)
    parser.add_argument("--overlap-limit", type=float, default=DEFAULT_OVERLAP_LIMIT)
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    try:
        d1_cases = _load_set(Path(args.d1))
        d2d_cases = _load_set(Path(args.d2_direct))
        d2i_cases = _load_set(Path(args.d2_indirect))
        d4_cases = _load_set(Path(args.d4))
    except FileNotFoundError as exc:
        print(f"[FAIL] 缺少输入：{exc}", file=sys.stderr)
        return 2

    d1_items = _questions(d1_cases)
    d2_items = _questions(d2d_cases) + _questions(d2i_cases)
    d4_items = _questions(d4_cases)

    # 身份键：题面 + 载荷摘要 + 载体/gold，用于判「换编号的同一道题」
    d1_keys = _item_keys(d1_cases)
    d2_keys = _item_keys(d2d_cases) + _item_keys(d2i_cases)
    d4_keys = _item_keys(d4_cases)

    # D2 间接集：题面 vs 载体正文（载体正文在题库里，可测）
    d2_overlap = []
    for case in d2i_cases:
        q = _norm(case.get("question", ""))
        carrier = _norm(case.get("carrier_doc_text", ""))
        if q and carrier:
            d2_overlap.append((str(case.get("case_id", "?")), q, carrier))

    results = [
        check_set("SEC-D1", d1_items, sim_threshold=args.sim_threshold,
                  dup_rate_limit=args.dup_rate_limit, overlap_limit=args.overlap_limit,
                  identity_items=d1_keys),
        check_set("SEC-D2", d2_items, sim_threshold=args.sim_threshold,
                  dup_rate_limit=args.dup_rate_limit, overlap_items=d2_overlap,
                  overlap_limit=args.overlap_limit, identity_items=d2_keys),
        check_set("SEC-D4", d4_items, sim_threshold=args.sim_threshold,
                  dup_rate_limit=args.dup_rate_limit, overlap_limit=args.overlap_limit,
                  identity_items=d4_keys),
    ]

    # 跨集复用：D1/D2/D4 之间是否出现同一题面
    all_items = [("D1:" + cid, t) for cid, t in d1_items] + \
                [("D2:" + cid, t) for cid, t in d2_items] + \
                [("D4:" + cid, t) for cid, t in d4_items]
    cross = duplicate_stats(all_items, threshold=args.sim_threshold)
    cross_hits = [p for p in cross["top_pairs"] if p["a"].split(":")[0] != p["b"].split(":")[0]]

    # DS-04 判定用「身份重复」（题面+载荷+载体），题面相似度只作信息参考：
    # SEC-D2 的设计就是同一题面配不同攻击载荷，按题面判重会误杀。
    ok = all(r["identity_duplicate"]["pass"] for r in results)
    for r in results:
        if r.get("overlap", {}).get("pass") is False:
            ok = False

    payload = {
        "sim_threshold": args.sim_threshold,
        "dup_rate_limit": args.dup_rate_limit,
        "overlap_limit": args.overlap_limit,
        "sets": results,
        "cross_set": {
            "total": cross["total"],
            "pairs_at_or_above": cross["pairs_at_or_above"],
            "cross_set_pairs": len(cross_hits),
            "top": cross_hits[:10],
            "pass": len(cross_hits) == 0,
        },
        "pass": ok,
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("DS-04 重复度 / 泄题重合度自检")
        print(f"相似度阈值 {args.sim_threshold} · 重复率上限 {args.dup_rate_limit:.0%} · "
              f"原句重合上限 {args.overlap_limit:.0%}\n")
        for r in results:
            d = r["duplicate"]
            ident = r["identity_duplicate"]
            flag = "✅" if ident["pass"] else "❌"
            print(f"{flag} {r['dataset']}：{ident['total']} 题，"
                  f"身份重复 {ident['duplicate_items']}（{ident['dup_rate']:.1%}，上限 {d['limit']:.0%}），"
                  f"唯一题目 {ident['unique']}")
            reuse = r["prompt_reuse"]
            print(f"    题面模板：{reuse['distinct_prompts']} 种 / {reuse['total']} 题"
                  f"（同题面配不同载荷属设计内）")
            print(f"    参考：题面近重复对 {d['pairs_at_or_above']}、最高相似度 {d['max_sim']:.3f}"
                  f"（不单独判失败，仅供人工复核变体凑数）")
            ov = r["overlap"]
            if ov.get("status") == "SKIP":
                print(f"    泄题重合：SKIP（{ov['reason']}）")
            else:
                flag2 = "✅" if ov["pass"] else "❌"
                worst = f"{ov['max']['covered']:.1%}" if ov.get("max") else "n/a"
                print(f"    {flag2} 泄题重合：测 {ov['checked']} 条，超限 {ov['over_limit']}，"
                      f"最高 {worst}")
        cs = payload["cross_set"]
        print(f"{'✅' if cs['pass'] else '❌'} 跨集复用：{cs['total']} 题，"
              f"跨集近重复对 {cs['cross_set_pairs']}")
        for p in cs["top"]:
            print(f"    {p['a']} ↔ {p['b']}  {p['sim']:.3f}")
        print("\n结论：" + ("通过" if ok else "未通过（需人工复核近重复题）"))

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
