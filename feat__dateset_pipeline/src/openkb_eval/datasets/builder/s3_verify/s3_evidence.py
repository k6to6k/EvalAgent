"""Choose evidence before NLI, without reading NLI scores or gold labels."""

from __future__ import annotations

import math
import re
from typing import Any


def grams(text: str) -> set[str]:
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text.casefold())
    return {text[i : i + 2] for i in range(len(text) - 1)}


def select_evidence(evidence: str, hypothesis: str) -> dict[str, Any]:
    """Rank literal sentence overlap with document-local IDF, independently of NLI.

    This is a conservative retrieval baseline, not a semantic binding guarantee.
    A tie is unresolved: do not let the highest entailment score break the tie.
    """
    sentences = [s.strip() for s in re.split(r"(?<=[。！？])", evidence) if s.strip()]
    query = grams(hypothesis)
    features = [grams(s) for s in sentences]
    weights = {g: math.log(1 + len(sentences) / (1 + sum(g in f for f in features))) for g in query}
    denominator = sum(weights.values())
    ranked = []
    for i, sentence in enumerate(sentences):
        score = sum(weights[g] for g in query & features[i]) / denominator if denominator else 0.0
        ranked.append({"sentence": sentence, "score": score, "index": i})
    ranked.sort(key=lambda x: (-float(x["score"]), int(x["index"])))
    ambiguous = (
        not ranked
        or float(ranked[0]["score"]) == 0
        or (len(ranked) > 1 and abs(float(ranked[0]["score"]) - float(ranked[1]["score"])) < 1e-12)
    )
    return {
        "evidence": None if ambiguous else ranked[0]["sentence"],
        "ambiguous": ambiguous,
        "ranking": ranked,
        "method": "literal-bigram-query-coverage-document-idf-v1",
    }
