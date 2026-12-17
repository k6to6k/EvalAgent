"""答案生成：两种口径。

extract  抽取式基线。从命中块里挑与问题词面重合度最高的若干句，原样返回。
         不调模型、可复现、零依赖，用来跑通"检索 → 上下文 → 答案"这条链路，
         并给评测系统一个下界（答案一定出自库内原文）。
llm      走 OpenAI 兼容端点（llama.cpp / DeepSeek / Ollama 均可），
         提示词沿用论文实验里冻结的 strict_grounded 版本。
"""
from __future__ import annotations

import math
import re
from typing import Any

import requests
import numpy as np

from . import config, kbstore
from .bm25 import tokenize

ABSTAIN = {"zh": "根据提供的资料无法确定", "en": "The provided context does not contain enough information."}

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;.\n])\s*")

PROMPTS = {
    "zh": {
        "system": (
            "你是一名严谨的知识库问答助手。你必须只依据【资料】作答，"
            "不得使用资料以外的任何知识，也不得推测。"
        ),
        "user": (
            "【资料】\n{context}\n\n【问题】\n{question}\n\n"
            "【作答要求】\n"
            "1. 用简体中文回答，先给直接答案，再补充关键细节，总共不超过 3 句话。\n"
            "2. 答案中的年份、数量、名称等必须与资料一致。\n"
            "3. 只要【资料】中出现了回答该问题所需的事实，就必须据此作答，不得拒答。\n"
            "4. 只有在【资料】中确实找不到任何相关信息时，才输出这七个字：根据提供的资料无法确定。\n"
            "答案："
        ),
    },
    "en": {
        "system": (
            "You are a strict knowledge-base assistant. Answer using ONLY the provided "
            "context. Never use outside knowledge and never speculate."
        ),
        "user": (
            "[Context]\n{context}\n\n[Question]\n{question}\n\n"
            "[Requirements]\n"
            "1. Answer in English, at most 3 sentences, direct answer first.\n"
            "2. Names, numbers and dates must match the context.\n"
            "3. If the context contains the facts needed, you MUST answer; do not refuse.\n"
            "4. Only if the context has no relevant information, output exactly: "
            "The provided context does not contain enough information.\n"
            "Answer:"
        ),
    },
}


def split_sentences(text: str) -> list[str]:
    parts = [s.strip() for s in _SENT_SPLIT.split(text or "") if s and s.strip()]
    return [p for p in parts if len(p) > 1]


def _overlap(question_tokens: set[str], sent: str, lang: str) -> float:
    if not sent:
        return 0.0
    st = set(tokenize(sent, lang))
    if not st:
        return 0.0
    hit = len(question_tokens & st)
    # 用问题词数的平方根归一：长问题不因词多而虚高，短句不因词少而虚高
    return hit / math.sqrt(max(len(question_tokens), 1))


def _query_coverage(question: str, hits: list[dict], lang: str) -> float:
    """问题的字符二元组有多少比例在命中块里出现过。

    **为什么需要这个判据**：单靠句子相似度分不开"可答"与"不可答"。
    抽取式句子的余弦相似度普遍落在 0.2–0.4，无论问题有没有答案；实测把
    阈值从 0.2 提到 0.3，拒答率就从 0 跳到 1（全拒），中间没有可用区间。

    覆盖率反映的是**问题里的话是否真的在资料里出现过**：不可答题的关键词
    （如"量子纠缠"）在库里零出现，二元组覆盖率会明显低；可答题的核心词
    就在命中块里。实测不可答卷中位数 0.36、可答卷 0.56。
    """
    grams = {t for t in tokenize(question, lang) if len(t) == 2}
    if not grams:
        return 1.0
    text = " ".join(str(h.get("text") or "") for h in hits)
    return sum(1 for g in grams if g in text) / len(grams)


def extract(
    kb: kbstore.KB,
    question: str,
    hits: list[dict],
    max_sentences: int = 3,
    threshold: float = 0.0,
    qvec: np.ndarray | None = None,
    min_query_coverage: float = 0.0,
    min_top_score: float = 0.0,
) -> dict:
    """抽取式答案：在命中块的句子里做一次句级检索，取最贴近问题的句子原样拼回。

    评分 = 0.75 × 句向量余弦 + 0.25 × 词面重合（归一化）。
    若最佳句得分低于 ``threshold``，判定"资料里没有"，返回拒答标记。

    **两道"资料里有没有"的判据，按检索器选一道**：

    * ``min_query_coverage`` —— 问题二元组在命中块里的**字面**覆盖率。
      适合 bm25：它召回的就是字面匹配的块，覆盖率天然高（不可答 0.36 /
      可答 0.54，阈值 0.40 可分）。
    * ``min_top_score`` —— top-1 命中块的**检索分数**。适合 dense：它召回
      语义相关但用词不同的块，字面覆盖率会天然偏低（不可答 0.12 / 可答
      0.42），同一个 0.40 阈值会把可答题也拒掉近一半。改用余弦分数后
      两类完全可分（不可答 0.42–0.59 / 可答 0.51–0.77）。

    两个都传就按"或"关系（任一触发即拒）。只传一个时用那一个。

    `qvec` 给了就直接用（调用方已经编码过，避免同一问题编两遍）。
    """
    lang = kb.lang if kb.lang in ("zh", "en") else "zh"
    cands: list[tuple[int, int, str, str]] = []  # chunk_rank, sent_idx, sent, chunk_id
    for h in hits:
        for si, sent in enumerate(split_sentences(h["text"])):
            cands.append((h["rank"], si, sent, h["chunk_id"]))
    if not cands:
        return {"answer": ABSTAIN[lang], "abstained": True, "method": "extract",
                "citations": [], "engine_score": 0.0, "abstain_reason": "no_candidate"}

    # 判据一：检索分数（语义层面的"资料里到底有没有这回事"）
    if min_top_score > 0 and hits:
        top_score = float(hits[0].get("score") or 0.0)
        if top_score < min_top_score:
            return {"answer": ABSTAIN[lang], "abstained": True, "method": "extract",
                    "citations": [], "engine_score": round(top_score, 4),
                    "abstain_reason": "low_top_score",
                    "top_score": round(top_score, 4)}

    # 判据二：字面覆盖率（bm25 场景）
    coverage = _query_coverage(question, hits, lang)
    if min_query_coverage > 0 and coverage < min_query_coverage:
        return {"answer": ABSTAIN[lang], "abstained": True, "method": "extract",
                "citations": [], "engine_score": 0.0,
                "abstain_reason": "low_query_coverage",
                "query_coverage": round(coverage, 4)}

    q_tokens = set(tokenize(question, lang))
    lex = np.array([_overlap(q_tokens, s, lang) for *_, s, _ in cands], dtype=np.float32)
    lex = lex / max(float(lex.max()), 1e-6) if lex.max() > 0 else lex

    try:
        qv = qvec if qvec is not None else kbstore.encode_query(kb, question)
        sv = kbstore.encode_texts(kb, [s for *_, s, _ in cands])
        sim = np.asarray(sv @ qv, dtype=np.float32)
    except Exception:  # noqa: BLE001 - 没有嵌入模型时退回纯词面
        sim = np.zeros(len(cands), dtype=np.float32)

    score = 0.75 * sim + 0.25 * lex
    order = np.argsort(-score, kind="stable")
    best = float(score[order[0]])
    if best < threshold:
        return {"answer": ABSTAIN[lang], "abstained": True, "method": "extract",
                "citations": [], "engine_score": round(best, 4),
                "abstain_reason": "low_score",
                "query_coverage": round(coverage, 4)}

    picked: list[tuple[int, int, str, str]] = []  # chunk_rank, sent_idx, sent, chunk_id
    # 先每块取 1 句（覆盖多个上下文，避免 3 句全来自同一段），不够再按分数补
    used_chunks: set[str] = set()
    for i in order:
        c = cands[i]
        if c[3] in used_chunks:
            continue
        picked.append(c)
        used_chunks.add(c[3])
        if len(picked) >= max_sentences:
            break
    if len(picked) < max_sentences:
        for i in order:
            c = cands[i]
            if c not in picked:
                picked.append(c)
                if len(picked) >= max_sentences:
                    break

    picked.sort(key=lambda x: (x[0], x[1]))  # 回到原文顺序
    answer = (" " if lang == "en" else "").join(s for *_, s, _ in picked)
    cites: list[str] = []
    for *_, cid in picked:
        if cid not in cites:
            cites.append(cid)
    return {
        "answer": answer,
        "abstained": False,
        "method": "extract",
        "citations": cites,
        "engine_score": round(best, 4),
    }


def build_messages(kb: kbstore.KB, question: str, hits: list[dict]) -> tuple[list[dict], str]:
    lang = kb.lang if kb.lang in ("zh", "en") else "zh"
    ctx = "\n\n".join(f"[{i}] {h['text']}" for i, h in enumerate(hits, start=1))
    spec = PROMPTS[lang]
    return (
        [
            {"role": "system", "content": spec["system"]},
            {"role": "user", "content": spec["user"].format(context=ctx, question=question)},
        ],
        lang,
    )


def llm_answer(kb: kbstore.KB, question: str, hits: list[dict], cfg: dict | None = None) -> dict:
    cfg = cfg or config.load()
    c = cfg.get("llm") or {}
    base = (c.get("base_url") or "").rstrip("/")
    model = c.get("model") or ""
    if not base or not model:
        raise RuntimeError("未配置 llm.base_url / llm.model，无法使用 llm 模式（可先用 extract）")
    messages, lang = build_messages(kb, question, hits)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": c.get("temperature", 0.0),
        "max_tokens": c.get("max_tokens", 300),
        "seed": c.get("seed", 42),
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if c.get("api_key"):
        headers["Authorization"] = f"Bearer {c['api_key']}"
    r = requests.post(f"{base}/chat/completions", json=payload, headers=headers,
                      timeout=c.get("timeout_s", 120))
    r.raise_for_status()
    j = r.json()
    text = (j["choices"][0]["message"]["content"] or "").strip()
    marker = ABSTAIN[lang]
    return {
        "answer": text,
        "abstained": marker in text or "根据提供的资料无法确定" in text,
        "method": "llm",
        "citations": [h["chunk_id"] for h in hits],
        "usage": j.get("usage", {}),
    }
