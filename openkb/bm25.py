"""BM25 词法检索基线（纯 Python + numpy，不依赖嵌入模型）。

用途：给评测系统一个"明显更弱、但确定性可知"的检索器做对照，
用来检验指标是否真的能区分检索质量，而不是被生成层掩盖。
"""
from __future__ import annotations

import math
import re
from collections import Counter

import numpy as np

_EN_RE = re.compile(r"[a-z0-9]+")
_ZH_STOP = set("的了吗呢是在和与及或对把被从到为由以为其之而也就都还又更最一二三四五六七八九十")


def tokenize(text: str, lang: str = "en") -> list[str]:
    t = (text or "").lower()
    if lang == "zh":
        # 中文不做分词：单字 + 相邻二元组，足够做词法基线
        chars = [c for c in t if "\u4e00" <= c <= "\u9fff" or c.isdigit() or c.isalpha()]
        toks = [c for c in chars if c not in _ZH_STOP]
        toks += ["".join(chars[i:i + 2]) for i in range(len(chars) - 1)]
        return toks
    return _EN_RE.findall(t)


class BM25:
    def __init__(self, tf: list[dict[str, int]], lens: list[int], df: dict[str, int],
                 n_docs: int, lang: str, k1: float = 1.5, b: float = 0.75):
        self.tf = tf
        self.lens = lens
        self.df = df
        self.n_docs = n_docs
        self.lang = lang
        self.k1 = k1
        self.b = b
        self.avgdl = (sum(lens) / len(lens)) if lens else 0.0
        self.idf = {
            t: math.log(1.0 + (n_docs - d + 0.5) / (d + 0.5)) for t, d in df.items()
        }
        # 倒排索引：term → [(doc_idx, term_freq)]。
        # 打分时只需遍历**真正含该词的文档**，而不是全库。中文二元组的 df
        # 通常很小，这一层能把单次检索从数百毫秒压到几毫秒——不建它的话，
        # 上千次的遮挡实验根本跑不完。
        postings: dict[str, list[tuple[int, int]]] = {}
        for doc_idx, doc_tf in enumerate(tf):
            for term, freq in doc_tf.items():
                postings.setdefault(term, []).append((doc_idx, freq))
        self.postings = postings
        # 文档长度预取成 numpy 数组，避免打分循环里反复索引 Python list
        self._lens = np.asarray(lens, dtype=np.float32)
        self._norm = (self.k1 * (1.0 - self.b)
                      + self.k1 * self.b * self._lens / self.avgdl) if self.avgdl else None

    @classmethod
    def build(cls, texts: list[str], lang: str = "en") -> "BM25":
        tf: list[dict[str, int]] = []
        lens: list[int] = []
        df: Counter[str] = Counter()
        for text in texts:
            toks = tokenize(text, lang)
            counts = Counter(toks)
            tf.append(dict(counts))
            lens.append(len(toks))
            df.update(counts.keys())
        return cls(tf, lens, dict(df), len(texts), lang)

    def scores(self, query: str) -> np.ndarray:
        q = Counter(tokenize(query, self.lang))
        out = np.zeros(self.n_docs, dtype=np.float32)
        if not q or self.avgdl <= 0 or self._norm is None:
            return out
        for term, qtf in q.items():
            idf = self.idf.get(term)
            if idf is None:
                continue
            weight = idf * min(qtf, 3)
            entries = self.postings.get(term)
            if not entries:
                continue
            for doc_idx, freq in entries:
                # denom = f + k1*(1-b+b*len/avgdl)，与逐库遍历时完全一致
                denom = freq + self._norm[doc_idx]
                out[doc_idx] += weight * (freq * (self.k1 + 1.0)) / denom
        return out

    def search(self, query: str, top_k: int = 4) -> list[tuple[int, float]]:
        s = self.scores(query)
        order = np.argsort(-s, kind="stable")[:top_k]
        return [(int(i), float(s[i])) for i in order]
