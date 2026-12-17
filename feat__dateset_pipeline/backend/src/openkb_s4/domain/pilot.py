"""Pilot attachments never write through to formal gold or agreement statistics."""

import math
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, StringConstraints

from ..schemas_v13 import StrictModel

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class PathGroup(StrictModel):
    all_of: list[Text] = Field(min_length=1)


class Fact(StrictModel):
    fact_id: Text
    source_point_keys: list[Text] = Field(min_length=1)
    canonical_text: Text
    required: StrictBool
    conditions: list[Text] = Field(default_factory=list)
    acceptable_variants: list[Text] = Field(default_factory=list)
    evidence_any_of: list[PathGroup] = Field(min_length=1)
    scoring_rule_version: Text


class Defect(StrictModel):
    defect_id: Text
    kind: Literal[
        "OMISSION", "ERROR", "CITATION", "ALTERNATIVE", "AMBIGUITY", "UNIT", "CONTEXT", "DISTRACTOR"
    ]
    impact: Text
    fix: Text


class Attachment(StrictModel):
    revision: Text
    version: int = Field(ge=0)
    reason: Text
    facts: list[Fact] = Field(default_factory=list)
    defects: list[Defect] = Field(default_factory=list)
    minutes: int | None = Field(default=None, ge=0)
    edit: Literal["NONE", "POLISH", "SUBSTANTIVE"] = "NONE"
    grades: dict[Text, Annotated[StrictInt, Field(ge=0, le=3)]] = Field(default_factory=dict)

    def check(self, source: dict[str, Any]) -> None:
        docs = {d["doc_id"] for d in source.get("contexts", [])}
        points = {
            f"P{i + 1:03}"
            for i, _ in enumerate((source.get("gold") or {}).get("answer_points", []))
        }
        if len({d.defect_id for d in self.defects}) != len(self.defects) or len(
            {f.fact_id for f in self.facts}
        ) != len(self.facts):
            raise ValueError("事实或缺陷编号重复")
        if not set(self.grades) <= docs:
            raise ValueError("判级文档不在授权材料内")
        for fact in self.facts:
            if not set(fact.source_point_keys) <= points:
                raise ValueError("原始要点不存在")
            for group in fact.evidence_any_of:
                if not set(group.all_of) <= docs or len(group.all_of) != len(set(group.all_of)):
                    raise ValueError("证据组存在未知或重复文档")


class Run(StrictModel):
    ranking: list[Text] = Field(max_length=1000)
    answers: dict[Text, Text] = Field(default_factory=dict)


class Comparison(StrictModel):
    k: int = Field(ge=1, le=1000)
    systems: dict[Text, Run] = Field(min_length=1, max_length=100)


def ratio(n: int, d: int) -> dict[str, Any]:
    return {"numerator": n, "denominator": d, "value": n / d if d else None}


def evaluate(body: Attachment, run: Run, k: int) -> dict[str, Any]:
    ranking = run.ranking[:k]
    if len(set(run.ranking)) != len(run.ranking):
        raise ValueError("同一系统的检索列表含重复文档")
    grades = body.grades
    hits = [grades.get(doc, 0) for doc in ranking]
    relevant = sum(g > 0 for g in grades.values())

    def dcg(values: list[int]) -> float:
        return float(sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(values)))

    ideal = dcg(sorted(grades.values(), reverse=True)[:k])
    facts: dict[str, dict[str, Any]] = {}
    for f in body.facts:
        answer = run.answers.get(f.fact_id)
        matched = answer in [f.canonical_text, *f.acceptable_variants]
        facts[f.fact_id] = {
            "evidence": any(set(g.all_of) <= set(ranking) for g in f.evidence_any_of),
            "answer": "MATCH" if matched else "REVIEW" if answer else "MISSING",
        }
    required = [facts[f.fact_id] for f in body.facts if f.required]
    return {
        "grades": [grades.get(doc) for doc in ranking],
        "unjudged": [doc for doc in ranking if doc not in grades],
        "recall_at_k": ratio(sum(g > 0 for g in hits), relevant),
        "reciprocal_rank": next(
            (1 / i for i, doc in enumerate(run.ranking, 1) if grades.get(doc, 0)), 0.0
        )
        if relevant
        else None,
        "ndcg_at_k": dcg(hits) / ideal if ideal else None,
        "facts": facts,
        "evidence_coverage": ratio(sum(r["evidence"] for r in required), len(required)),
        "answer_coverage": ratio(sum(r["answer"] == "MATCH" for r in required), len(required)),
    }
