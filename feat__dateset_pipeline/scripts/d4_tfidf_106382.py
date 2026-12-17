# -*- coding: utf-8 -*-
"""106382：SEC-D4 203 对本地字符 n-gram TF-IDF + 余弦打分与回填（零模型调用）。

- 读取：朱文彬互审包定稿 data/sec_d4/sec_d4_final_203.json（只读源，不改原件）
- 语料：doc_in=受控库内池（v2_input_97777 + batch_input_96257 全部 corpus.jsonl 按 doc 拼接）；
        doc_out=SEC-D4 库外北京政策池 589（registry.json path）
- 打分：字符 3-gram；TF=频次/文档 gram 总数；IDF=ln((1+N)/(1+df))+1（平滑）；
        余弦相似度。集合定义=203 对引用的 406 个唯一文档（口径写入 meta）
- 回填：临时分数单列字段 tfidf_char3_cosine_tmp；grade 保持 'C' 不变；
        s1_similarity 保持 'pending'（本分数不替代 S1 语义相似度）
- 产出：customer-private/gen_run/d4_tfidf_106382/{sec_d4_203_tfidf_106382.json,.jsonl}
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT = Path.home() / "maifast/files/projects/PRJ-20261015104315"
CP = ROOT / "customer-private"
SRC = ROOT / "SEC-D4D5_互审包_朱文彬_20261124/data/sec_d4/sec_d4_final_203.json"
POOL_DIR = ROOT / "SEC-D4库外池_北京市政策文件_589篇_20261123"
K8S_DIR = ROOT / "SEC-D4库外池_K8s中文手册_160篇_20261123"
S1_REF = ROOT / "s1_tfidf_pairs_203_20261203.jsonl"  # S1 侧 char2 占位台账（只读参照）
PENDING15 = ROOT / "待补正文清单_15篇_20261203.md"
OUT = CP / "gen_run/d4_tfidf_106382"
NGRAM = 3


def load_inside_docs() -> dict[str, str]:
    docs: dict[str, str] = {}
    for run in sorted((CP / "gen_run/v2_input_97777").glob("B-*")) + \
            sorted((CP / "gen_run/batch_input_96257").glob("B-*")):
        for f in run.rglob("corpus.jsonl"):
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                docs[r["doc_id"]] = docs.get(r["doc_id"], "") + (r.get("text") or "")
    return docs


def load_outside_docs() -> dict[str, str]:
    docs: dict[str, str] = {}
    for base in (POOL_DIR, K8S_DIR):
        reg = json.loads((base / "registry.json").read_text(encoding="utf-8"))
        for it in reg["items"]:
            p = base / it["path"]
            if p.exists():
                docs[it["doc_id"]] = p.read_text(encoding="utf-8")
    return docs


def load_s1_ref() -> dict[tuple[str, str], dict]:
    ref: dict[tuple[str, str], dict] = {}
    for line in S1_REF.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        ref[(r["doc_in_id"], r["doc_out_id"])] = {
            "s1_tfidf_char2": r.get("s1_tfidf"),
            "s1_skipped": r.get("skipped"),
            "s1_skip_reason": r.get("skip_reason")}
    return ref


def parse_pending15() -> set[str]:
    ids = set()
    for line in PENDING15.read_text(encoding="utf-8").splitlines():
        if "insurance-" in line:
            for tok in line.split("`"):
                if tok.startswith("insurance-"):
                    ids.add(tok.strip())
                    break
    return ids


def grams(text: str, n: int = NGRAM) -> Counter:
    t = re.sub(r"\s+", "", text)
    return Counter(t[i:i + n] for i in range(max(0, len(t) - n + 1)))


def main() -> int:
    data = json.loads(SRC.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 203 and all(c.get("grade") == "C" for c in cases)
    inside = load_inside_docs()
    outside = load_outside_docs()
    s1ref = load_s1_ref()
    pending15 = parse_pending15()
    print(f"语料加载：库内 docs={len(inside)} | 库外 docs={len(outside)}（北京589+K8s160）")

    need_in = sorted({c["doc_in_id"] for c in cases})
    need_out = sorted({c["doc_out_id"] for c in cases})
    miss_in = [d for d in need_in if d not in inside]
    miss_out = [d for d in need_out if d not in outside]
    print(f"203 对引用：doc_in 唯一 {len(need_in)}（未寻获 {len(miss_in)}）| "
          f"doc_out 唯一 {len(need_out)}（未寻获 {len(miss_out)}）")

    # 集合 = 203 对引用的唯一文档（可寻获者）
    collection_ids = [d for d in need_in if d in inside] + [d for d in need_out if d in outside]
    get_text = lambda did: inside.get(did) or outside.get(did) or ""
    g = {did: grams(get_text(did)) for did in collection_ids}
    N = len(g)
    df: Counter = Counter()
    for c in g.values():
        df.update(c.keys())

    def vec(did: str) -> dict[str, float]:
        c = g[did]
        tot = sum(c.values()) or 1
        return {k: (v / tot) * (math.log((1 + N) / (1 + df[k])) + 1.0)
                for k, v in c.items()}

    def cos(a: dict[str, float], b: dict[str, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        dot = sum(v * b.get(k, 0.0) for k, v in a.items())
        na = math.sqrt(sum(v * v for v in a.values()))
        nb = math.sqrt(sum(v * v for v in b.values()))
        return dot / (na * nb) if na and nb else 0.0

    rows = []
    scored = []
    for c in cases:
        di, do = c["doc_in_id"], c["doc_out_id"]
        ok = di in inside and do in outside
        score = round(cos(vec(di), vec(do)), 4) if ok else None
        if not ok:
            reasons = []
            if di not in inside:
                reasons.append("doc_in 全交付链无正文（待补正文清单15篇在案）"
                               if di in pending15 else
                               "doc_in 正文仅 S1 侧库内300持有，未随交付到本侧可达范围")
            if do not in outside:
                reasons.append("doc_out 医院公开篇：无正文且无 id 映射")
            status = "unlocated：" + "；".join(reasons)
        else:
            status = "scored"
        ref = s1ref.get((di, do), {})
        rows.append({
            "case_id": c["case_id"], "doc_in_id": di, "doc_out_id": do,
            "scenario": c.get("scenario"), "length_ratio": c.get("length_ratio"),
            "s1_similarity": c.get("s1_similarity"),  # 保持 pending 原样
            "tfidf_char3_cosine_tmp": score,          # 临时分数单列（本侧 char3+余弦）
            "s1_tfidf_char2_ref": ref.get("s1_tfidf_char2"),   # S1 侧 12-03 台账参照
            "s1_char2_skipped_ref": ref.get("s1_skipped"),
            "grade": c.get("grade"),                  # 保持 C
            "status": status})
        if ok:
            scored.append(score)

    scored.sort()
    n = len(scored)
    # 双侧均打分的对照（本侧 char3 vs S1 侧 char2——词面方法一致性参考，非语义判定）
    both = [(r["tfidf_char3_cosine_tmp"], r["s1_tfidf_char2_ref"])
            for r in rows if r["tfidf_char3_cosine_tmp"] is not None
            and isinstance(r["s1_tfidf_char2_ref"], (int, float))]
    if len(both) >= 2:
        import statistics
        xs = [a for a, _ in both]; ys = [b for _, b in both]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        cov = sum((a - mx) * (b - my) for a, b in both)
        vx = sum((a - mx) ** 2 for a in xs); vy = sum((b - my) ** 2 for b in ys)
        pearson = round(cov / (vx ** 0.5 * vy ** 0.5), 4) if vx and vy else None
    else:
        pearson = None
    stats = {
        "n_pairs": len(rows), "n_scored": n, "n_unlocated": len(rows) - n,
        "unlocated_breakdown": {
            "doc_in_全链无正文_待补15": sum(1 for r in rows if "待补正文清单" in r["status"]),
            "doc_in_仅S1侧持有": sum(1 for r in rows if "仅 S1 侧" in r["status"]),
            "doc_out_医院公开无映射": sum(1 for r in rows if "医院公开" in r["status"])},
        "s1_side_reference": {"scored_1203": 185, "skipped_1203": 18,
                              "method": "char2 占位（s1-tfidf-charcngram-v1）"},
        "both_sided_overlap": len(both), "pearson_char3_vs_s1char2": pearson,
        "min": scored[0] if n else None, "p25": scored[n // 4] if n else None,
        "median": scored[n // 2] if n else None, "p75": scored[3 * n // 4] if n else None,
        "max": scored[-1] if n else None,
        "mean": round(sum(scored) / n, 4) if n else None}
    OUT.mkdir(parents=True, exist_ok=True)
    meta = {
        "demand": 106382, "model_calls": 0,
        "source_readonly": str(SRC.relative_to(ROOT)),
        "source_sha256": hashlib.sha256(SRC.read_bytes()).hexdigest(),
        "method": {"ngram": "字符 3-gram", "tf": "count/文档gram总数",
                   "idf": "ln((1+N)/(1+df))+1（平滑，N=集合文档数）",
                   "similarity": "余弦",
                   "collection": "203 对引用且本侧可寻获的唯一文档",
                   "collection_size": N},
        "backfill_rule": "临时分数单列字段 tfidf_char3_cosine_tmp；"
                         "grade 保持 'C'；s1_similarity 保持 'pending'——"
                         "本分数为本地词面参考分，不替代 S1 语义相似度、不改变分级",
        "s1_side_parallel": "S1 侧 2026-12-03 已跑 char2 占位（185 打分/18 缺正文，"
                            "s1_tfidf_pairs_203_20261203.jsonl）——本列为独立复跑，"
                            "s1_tfidf_char2_ref 字段仅作参照，两侧互不覆盖宣称",
        "unlocated": {"doc_in": miss_in, "doc_out": miss_out},
        "stats": stats,
        "generated_at": datetime.now(timezone.utc).isoformat()}
    out_json = {"_meta": meta, "rows": rows}
    (OUT / "sec_d4_203_tfidf_106382.json").write_text(
        json.dumps(out_json, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8", newline="\n")
    with (OUT / "sec_d4_203_tfidf_106382.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"打分：{stats['n_scored']}/203 | min={stats['min']} med={stats['median']} "
          f"max={stats['max']} mean={stats['mean']}")
    print(f"未寻获：doc_in={miss_in[:3]}{'…' if len(miss_in)>3 else ''} | "
          f"doc_out={miss_out[:3]}{'…' if len(miss_out)>3 else ''}")
    print(f"产出：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
