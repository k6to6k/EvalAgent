"""知识库评测：一条命令测完一个库，输出可读报告。

设计立场
--------
**不改被测系统。** 判分全在这里做，不信被测系统自己报的 `refused`——
它可能因为答案末尾带一长串来源网址而把"没找到"报成"有回答"。

用法
----
    # 用现成题库
    python scripts/kb_eval.py --base-url http://127.0.0.1:8091 \
        --dataset eval/datasets/HNU-GRAD-mini

    # 只探测接入能力，不跑题
    python scripts/kb_eval.py --base-url http://127.0.0.1:8091 --probe-only

    # 换个库 / 换 topK
    python scripts/kb_eval.py --base-url http://10.0.0.5:8091 \
        --dataset my_cases.jsonl --topk 10 --out report.json

题库格式（cases.jsonl，一行一题）：
    {"case_id","question","gold_doc_ids":[...],"gold_chunk_ids":[...],"gold_answer"}

判分口径
--------
1. 事实单元 = gold_answer 里的数字 + 书名号/引号内专名；
2. 证据命中 = top-k 任一块正文覆盖 ≥50% 事实单元；
3. 答案正确 = 答案覆盖 ≥50% 事实单元（不看它有没有加免责声明）；
4. 拒答 = 剥掉 URL 与片段标记后，正文只剩"未找到"一类套话。

不依赖模型的"自述"，只依赖可核对的事实。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

NUM = re.compile(r"\d+(?:\.\d+)?")
QUOTED = re.compile(r"《([^》]{2,24})》|[“\"]([^”\"]{2,24})[”\"]")
REFUSE = re.compile(r"(资料中未找到|没有找到相关信息|无相关信息|无法回答|无法确定|未能找到)")


# ---------------------------------------------------------------- HTTP
def _req(url: str, payload: dict | None = None, timeout: int = 180):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
        return {"ok": True, "status": 200, "ms": int((time.perf_counter() - t0) * 1000), "body": body}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "ms": int((time.perf_counter() - t0) * 1000),
                "body": e.read().decode("utf-8", "replace")[:200]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": 0, "ms": int((time.perf_counter() - t0) * 1000),
                "body": f"{type(e).__name__}: {e}"[:200]}


def probe(base: str) -> dict:
    """探测对方能提供什么，据此判定接入级别。只读，不调用任何写接口。"""
    caps = {}
    for name, path in (("health", "/health"), ("version", "/version"), ("config", "/config"),
                       ("stats", "/stats"), ("docs", "/docs?limit=1"), ("chunks", "/chunks?limit=1")):
        r = _req(base + path, timeout=15)
        caps[name] = {"ok": r["ok"], "status": r["status"]}
    has = {k for k, v in caps.items() if v["ok"]}

    if "chunks" in has or "docs" in has:
        level, why = "L2", "有库枚举（文档/块）与指纹，可算语料健康度与版本可比性"
    elif "stats" in has or "version" in has:
        level, why = "L1+", "有检索与计数，但缺全量枚举，语料类指标不可算"
    else:
        level, why = "L1", "只有检索接口，能算召回但拿不到库的元信息"

    info = {"level": level, "why": why, "endpoints": sorted(has),
            "missing": sorted({"health", "version", "config", "stats", "docs", "chunks"} - has)}
    v = _req(base + "/version", timeout=15)
    if v["ok"]:
        b = v["body"]
        info["versionHash"] = b.get("versionHash")
        info["corpus"] = {k: b.get(k) for k in ("chunks", "documents", "collections", "vectors")
                          if k in b}
    c = _req(base + "/config", timeout=15)
    if c["ok"] and isinstance(c["body"], dict) and "retrieval" in c["body"]:
        r = c["body"]["retrieval"]
        info["retrieval"] = {k: r.get(k) for k in ("topK", "minScore", "fusion", "embedModel")}
    return info


# ---------------------------------------------------------------- 判分
def facts(answer: str) -> list[str]:
    out = NUM.findall(answer or "")
    for a, b in QUOTED.findall(answer or ""):
        if a or b:
            out.append(a or b)
    seen, uniq = set(), []
    for f in out:
        if f and f not in seen:
            seen.add(f)
            uniq.append(f)
    return uniq


def ratio(fs: list[str], text: str) -> float:
    if not fs:
        return 0.0
    return sum(1 for f in fs if f in (text or "")) / len(fs)


def answer_body(text: str) -> str:
    """剥掉来源网址与片段标记——它们会让"没找到"看起来像一段有内容的回答。"""
    t = re.sub(r"https?://\S+", "", text or "")
    t = re.sub(r"[\[（(]\s*片段\s*\d+\s*[\]）)]", " ", t)
    t = re.sub(r"(来源网址|来源|出处)\s*[:：]", " ", t)
    return t.strip(" 。，,;；()（）\n")


def judge(answer: str) -> tuple[bool, bool]:
    """返回 (是否拒答, 是否作答)。只看正文，不看模型自述。"""
    body = answer_body(answer)
    if not body:
        return True, False
    refused = bool(REFUSE.search(body)) and len(body) < 60
    return refused, not refused


# ---------------------------------------------------------------- 评测
def evaluate(base: str, cases: list[dict], topk: int) -> dict:
    rows, s_lat, c_lat = [], [], []
    for c in cases:
        fs = facts(c.get("gold_answer") or "")
        q = c["question"]

        r = _req(base + "/search", {"query": q, "topK": topk})
        if not r["ok"]:
            rows.append({"case_id": c["case_id"], "question": q, "error": f"search {r['status']}"})
            continue
        s_lat.append(r["ms"])
        hits = r["body"].get("results") or []
        ck = [h.get("chunkKey") for h in hits]
        dk = [h.get("docKey") for h in hits]

        ev_rank = None
        for i, h in enumerate(hits, 1):
            if ratio(fs, h.get("text") or "") >= 0.5:
                ev_rank = i
                break

        strict_rank = None
        g_c = (c.get("gold_chunk_ids") or [None])[0]
        if g_c and g_c in ck:
            strict_rank = ck.index(g_c) + 1
        g_d = (c.get("gold_doc_ids") or [None])[0]
        doc_hit = bool(g_d) and g_d in dk

        ch = _req(base + "/chat", {"messages": [{"role": "user", "content": q}], "topK": topk})
        answered = refused = False
        ans, a_ratio = "", 0.0
        if ch["ok"]:
            c_lat.append(ch["ms"])
            ans = ch["body"].get("answer") or ""
            refused, answered = judge(ans)
            a_ratio = ratio(fs, ans)
        answer_ok = a_ratio >= 0.5 if fs else (answered and len(answer_body(ans)) > 8)

        if not fs:
            kind = "no_fact_units"
        elif not ev_rank:
            kind = "no_evidence"
        elif refused:
            kind = "evidence_but_refused"
        elif not answer_ok:
            kind = "wrong_answer"
        else:
            kind = "ok"

        rows.append({
            "case_id": c["case_id"], "question": q,
            "strict_rank": strict_rank, "doc_hit": doc_hit, "evidence_rank": ev_rank,
            "refused": refused, "answer_ratio": round(a_ratio, 2), "answer_ok": answer_ok,
            "kind": kind, "answer": ans[:120],
        })

    ok_rows = [r for r in rows if "error" not in r]
    n = len(ok_rows) or 1
    dist: dict[str, int] = {}
    for r in ok_rows:
        dist[r["kind"]] = dist.get(r["kind"], 0) + 1

    return {
        "n": len(ok_rows),
        "errors": [r for r in rows if "error" in r],
        "metrics": {
            "strict_recall@k": round(sum(1 for r in ok_rows if r["strict_rank"]) / n, 4),
            "doc_recall@k": round(sum(1 for r in ok_rows if r["doc_hit"]) / n, 4),
            "evidence_recall@k": round(sum(1 for r in ok_rows if r["evidence_rank"]) / n, 4),
            "evidence_mrr": round(sum(1 / r["evidence_rank"] for r in ok_rows if r["evidence_rank"]) / n, 4),
            "answer_correct": round(sum(1 for r in ok_rows if r["answer_ok"]) / n, 4),
            "refusal_rate": round(sum(1 for r in ok_rows if r["refused"]) / n, 4),
            "search_ms_median": int(statistics.median(s_lat)) if s_lat else 0,
            "chat_ms_median": int(statistics.median(c_lat)) if c_lat else 0,
        },
        "distribution": dist,
        "cases": rows,
    }


# ---------------------------------------------------------------- 报告
ADVICE = {
    "no_evidence": "检索没找到含答案的块。看是否缺关键词召回（精确编号/文件号查不到），或该年份占比太低被候选池截断。",
    "evidence_but_refused": "检索找到了证据，生成层却拒答。多半是提示词过严或上下文里混了多个年份的同类文件，建议给文档加年份/批次元数据并在提问时约束。",
    "wrong_answer": "答了但事实不对。检查是否用了相邻年份的片段作答，或模型在补全不存在的数字。",
    "no_fact_units": "该题 gold 答案里没有数字或专名，规则判分不可靠，需人工复核。",
}


def report(meta: dict, res: dict, topk: int) -> str:
    m = res["metrics"]
    lines = []
    add = lines.append
    add("=" * 62)
    add("知识库评测报告")
    add("=" * 62)
    add(f"接入级别   {meta['level']}  （{meta['why']}）")
    add(f"可用接口   {', '.join(meta['endpoints']) or '无'}")
    if meta.get("missing"):
        add(f"缺失接口   {', '.join(meta['missing'])}")
    if meta.get("versionHash"):
        add(f"库版本     {meta['versionHash']}   {meta.get('corpus') or ''}")
    if meta.get("retrieval"):
        add(f"检索参数   {meta['retrieval']}")
    add("")
    add(f"题数 {res['n']}    topK {topk}")
    add("-" * 62)
    add(f"检索  strict_recall@{topk}   {m['strict_recall@k']:.1%}   命中出题那一块")
    add(f"      doc_recall@{topk}     {m['doc_recall@k']:.1%}   命中出题那篇文档")
    add(f"      evidence_recall   {m['evidence_recall@k']:.1%}   找到含答案的证据")
    add(f"      evidence_mrr      {m['evidence_mrr']:.3f}")
    add(f"问答  answer_correct    {m['answer_correct']:.1%}")
    add(f"      refusal_rate      {m['refusal_rate']:.1%}")
    add(f"延迟  search {m['search_ms_median']}ms   chat {m['chat_ms_median']}ms")
    add("")
    add("失败分布")
    for k, v in sorted(res["distribution"].items(), key=lambda x: -x[1]):
        label = {"ok": "答对", "evidence_but_refused": "证据在但拒答",
                 "no_evidence": "检索未命中", "wrong_answer": "答非所问",
                 "no_fact_units": "判分不可靠"}.get(k, k)
        add(f"  {label:12s} {v:3d} 题")
        if k in ADVICE and v:
            add(f"    → {ADVICE[k]}")
    if res["errors"]:
        add("")
        add(f"请求失败 {len(res['errors'])} 题（不计入指标）")
        for e in res["errors"][:5]:
            add(f"  {e['case_id']}  {e['error']}")
    add("=" * 62)
    add("说明：gold 由块级反推生成，gold 块必然在库内，分数偏乐观；")
    add("      只用于机制验证与同一系统的纵向对比，不作跨系统水位。")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="测一个知识库：能力探测 + 跑题库 + 出报告")
    ap.add_argument("--base-url", default="http://127.0.0.1:8091")
    ap.add_argument("--dataset", default="eval/datasets/HNU-GRAD-mini",
                    help="题库目录（含 cases.jsonl）或 cases.jsonl 路径")
    ap.add_argument("--topk", type=int, default=5)
    ap.add_argument("--probe-only", action="store_true")
    ap.add_argument("--out", default="", help="报告 JSON 输出路径")
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    print(f"[1/3] 探测 {base} 的接入能力 ……", flush=True)
    meta = probe(base)
    print(f"      级别 {meta['level']}：{meta['why']}", flush=True)

    if args.probe_only:
        print(json.dumps(meta, ensure_ascii=False, indent=2))
        return 0

    ds = Path(args.dataset)
    path = ds / "cases.jsonl" if ds.is_dir() else ds
    if not path.is_file():
        print(f"找不到题库：{path}", file=sys.stderr)
        return 1
    cases = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    print(f"[2/3] 题库 {path} 共 {len(cases)} 题", flush=True)

    v0 = meta.get("versionHash")
    print("[3/3] 逐题评测 ……", flush=True)
    res = evaluate(base, cases, args.topk)

    v1 = (_req(base + "/version", timeout=15)["body"] or {}).get("versionHash")
    if v0 and v1 and v0 != v1:
        res.setdefault("warnings", []).append(
            f"评测期间库版本变了：{v0} → {v1}，这批分数不可与其他批次比较")

    print("\n" + report(meta, res, args.topk))
    if res.get("warnings"):
        for w in res["warnings"]:
            print(f"\n[警告] {w}")

    if args.out:
        Path(args.out).write_text(json.dumps({"meta": meta, "result": res}, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(f"\nJSON 已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
