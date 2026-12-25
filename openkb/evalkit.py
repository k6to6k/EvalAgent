"""批量评测：检索指标 + 答案指标。

检索指标（对每个问题都需要 gold_chunk_ids）：
    hit@k        top-k 里是否至少命中一个 gold 块
    recall@k     gold 块被召回的比例
    precision@k  召回的块里 gold 的占比
    mrr          第一个 gold 块名次的倒数
答案指标（需要 reference_answer；E1 另有 key_facts）：
    em / f1      归一化后的精确匹配与词级 F1
    key_fact_recall  key_facts 被答案覆盖的比例（只有 E1 有）
    abstain_rate  输出拒答的比例
    answer_rate   未拒答的比例（E1 的 8 道无答案题上，这个值越低越好）
"""
from __future__ import annotations

import csv
import json
import re
import time
from pathlib import Path
from typing import Any

from . import config, generate, kbstore
from .bm25 import tokenize

_PUNCT = re.compile(r"[\s\u3000，。、；：！？,.;:!?\"'“”‘’()（）\[\]【】—\-…~`]+")


def norm(text: str) -> str:
    return _PUNCT.sub("", (text or "").lower())


def tokens(text: str, lang: str) -> list[str]:
    if lang == "zh":
        return [c for c in norm(text)]
    return [t for t in tokenize(norm(text), "en")]


def exact_match(pred: str, ref: str) -> float:
    return 1.0 if norm(pred) == norm(ref) and norm(ref) else 0.0


def token_f1(pred: str, ref: str, lang: str) -> float:
    p, r = tokens(pred, lang), tokens(ref, lang)
    if not p or not r:
        return 0.0
    common: dict[str, int] = {}
    ref_count: dict[str, int] = {}
    for t in r:
        ref_count[t] = ref_count.get(t, 0) + 1
    for t in p:
        if ref_count.get(t, 0) > 0:
            common[t] = common.get(t, 0) + 1
            ref_count[t] -= 1
    same = sum(common.values())
    if same == 0:
        return 0.0
    precision, recall = same / len(p), same / len(r)
    return 2 * precision * recall / (precision + recall)


def retrieval_metrics(retrieved_ids: list[str], gold_ids: list[str], k: int) -> dict[str, Any]:
    if not gold_ids:
        return {"hit_at_k": None, "recall_at_k": None, "precision_at_k": None, "mrr": None}
    top = retrieved_ids[:k]
    hit = [c for c in top if c in set(gold_ids)]
    return {
        "hit_at_k": 1.0 if hit else 0.0,
        "recall_at_k": len(set(hit)) / len(set(gold_ids)),
        "precision_at_k": len(hit) / len(top) if top else 0.0,
        "mrr": next((1.0 / (i + 1) for i, c in enumerate(top) if c in set(gold_ids)), 0.0),
    }


def key_fact_recall(answer: str, key_facts: list[str]) -> float | None:
    if not key_facts:
        return None
    a = norm(answer)
    hit = sum(1 for f in key_facts if norm(f) and norm(f) in a)
    return hit / len(key_facts)


def evaluate_item(
    kb: kbstore.KB,
    qa: dict,
    *,
    retriever: str = "dense",
    answer_mode: str = "extract",
    top_k: int = 4,
    cfg: dict | None = None,
) -> dict:
    cfg = cfg or config.load()
    q = qa["question"]
    t0 = time.time()
    hits = kbstore.search(kb, q, retriever=retriever, top_k=top_k)
    t_retr = time.time() - t0

    acfg = cfg.get("answer") or {}
    t1 = time.time()
    if answer_mode == "llm":
        out = generate.llm_answer(kb, q, hits, cfg)
    else:
        out = generate.extract(
            kb, q, hits,
            max_sentences=int(acfg.get("max_sentences", 3)),
            threshold=float(acfg.get("abstain_threshold", 0.0)),
        )
    t_ans = time.time() - t1

    gold = list(qa.get("gold_chunk_ids") or [])
    ret_ids = [h["chunk_id"] for h in hits]
    row: dict[str, Any] = {
        "qid": qa["qid"],
        "type": qa.get("type", ""),
        "answerable": bool(qa.get("answerable", True)),
        "question": q,
        "reference_answer": qa.get("reference_answer", ""),
        "answer": out["answer"],
        "abstained": bool(out.get("abstained")),
        "retriever": retriever,
        "answer_mode": answer_mode,
        "top_k": top_k,
        "n_gold": len(gold),
        "gold_chunk_ids": gold,
        "retrieved_chunk_ids": ret_ids,
        "latency_retrieval_s": round(t_retr, 4),
        "latency_answer_s": round(t_ans, 4),
    }
    row.update(retrieval_metrics(ret_ids, gold, top_k))
    latin = kb.lang if kb.lang in ("zh", "en") else "zh"
    row["em"] = exact_match(out["answer"], qa.get("reference_answer", ""))
    row["f1"] = token_f1(out["answer"], qa.get("reference_answer", ""), latin)
    kfr = key_fact_recall(out["answer"], qa.get("key_facts") or [])
    row["key_fact_recall"] = kfr
    return row


def summarize(rows: list[dict]) -> dict:
    def mean(key: str, subset: list[dict] | None = None) -> float | None:
        vals = [r[key] for r in (subset or rows) if r.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    answerable = [r for r in rows if r["answerable"]]
    unanswerable = [r for r in rows if not r["answerable"]]
    by_type: dict[str, dict] = {}
    for t in sorted({r["type"] for r in rows}):
        sub = [r for r in rows if r["type"] == t]
        by_type[t] = {
            "n": len(sub),
            "hit_at_k": mean("hit_at_k", sub),
            "recall_at_k": mean("recall_at_k", sub),
            "mrr": mean("mrr", sub),
            "f1": mean("f1", sub),
            "abstain_rate": round(sum(1 for r in sub if r["abstained"]) / len(sub), 4),
        }
    return {
        "n": len(rows),
        "n_answerable": len(answerable),
        "n_unanswerable": len(unanswerable),
        "hit_at_k": mean("hit_at_k"),
        "recall_at_k": mean("recall_at_k"),
        "precision_at_k": mean("precision_at_k"),
        "mrr": mean("mrr"),
        "em": mean("em"),
        "f1": mean("f1"),
        "key_fact_recall": mean("key_fact_recall"),
        "abstain_rate": round(sum(1 for r in rows if r["abstained"]) / len(rows), 4) if rows else None,
        "answer_rate_on_unanswerable": (
            round(sum(1 for r in unanswerable if not r["abstained"]) / len(unanswerable), 4)
            if unanswerable else None
        ),
        "mean_latency_retrieval_s": mean("latency_retrieval_s"),
        "by_type": by_type,
    }


def run(
    kb_name: str,
    *,
    retriever: str = "dense",
    answer_mode: str = "extract",
    top_k: int = 4,
    limit: int | None = None,
    out_dir: Path | None = None,
    tag: str = "",
) -> dict:
    cfg = config.load()
    kb = kbstore.get_kb(kb_name)
    if not kb.qa:
        raise ValueError(
            f"知识库 {kb_name!r} 没有 qa.jsonl（没有题目就算不出分数）。"
            f"先往里放一份 qa.jsonl（字段见 docs/不懂技术怎么测自己的知识库.md 第七节）；"
            f"只想人工看返回，用 scripts/probe_cli.py query / retrieve。")
    qas = kb.qa[:limit] if limit else kb.qa
    rows = [
        evaluate_item(kb, qa, retriever=retriever, answer_mode=answer_mode, top_k=top_k, cfg=cfg)
        for qa in qas
    ]
    summary = summarize(rows)
    summary.update({
        "kb": kb_name,
        "retriever": retriever,
        "answer_mode": answer_mode,
        "top_k": top_k,
        "tag": tag,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{tag + '_' if tag else ''}{kb_name}__{retriever}__{answer_mode}__k{top_k}"
        with (out_dir / f"{stem}.json").open("w", encoding="utf-8") as f:
            json.dump({"summary": summary, "items": rows}, f, ensure_ascii=False, indent=2)
        cols = ["qid", "type", "answerable", "hit_at_k", "recall_at_k", "precision_at_k", "mrr",
                "em", "f1", "key_fact_recall", "abstained", "n_gold", "question",
                "reference_answer", "answer"]
        with (out_dir / f"{stem}.csv").open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    return {"summary": summary, "items": rows}
