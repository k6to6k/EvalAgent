"""离线演示计算接口；使用合成材料，不是公司知识库的实测结果。

仓库根目录：PYTHONPATH=src python tools/demo_metrics.py
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from openkb_eval.metrics.answer_inputs import AnswerSample, answer_material
from openkb_eval.metrics.asset import compute_embedding_consistency, compute_stale_doc_rate
from openkb_eval.metrics.backend_results import ResultScope, to_backend_result
from openkb_eval.metrics.business import OutcomeSample, compute_self_solve_rate
from openkb_eval.metrics.common import Judgement
from openkb_eval.metrics.inputs import RetrievalSample
from openkb_eval.metrics.probe_inputs import build_answer_sample
from openkb_eval.metrics.qa import compute_refusal
from openkb_eval.metrics.retrieval import compute_ndcg, compute_recall
from openkb_eval.metrics.service import compute_metric
from openkb_eval.probes.types import Chunk, DocMeta, QueryResult, RetrieveResult
from openkb_eval.probes.validation import parse_response


def demo_answer_correctness() -> dict[str, Any]:
    observation = parse_response(
        "query",
        {
            "answer": "提交发票即可。",
            "citations": [],
            "latency_ms": 0,
            "tokens_in": 0,
            "tokens_out": 0,
        },
    )
    sample = build_answer_sample(
        observation,
        case_id="demo-qa-1",
        dataset_id="QA-D5",
        track="PRIVATE",
        question="报销需要什么材料？",
        gold_answer="提交发票并填写报销单。",
        key_facts=("提交发票", "填写报销单"),
    )
    # 人工设定模拟裁判输出，版本值也仅供演示。
    digest = answer_material(sample)
    judgements = {
        fact: Judgement(label, digest, judge_version="demo", prompt_version="demo")
        for fact, label in zip(sample.key_facts, ("covered", "untouched"), strict=True)
    }
    scored_sample = replace(sample, fact_judgements=judgements)
    stale_sample = replace(
        scored_sample,
        response=replace(scored_sample.response, answer="提交发票并填写报销单。"),
    )
    scope = ResultScope("demo-task", "demo-adapter", "合成示例", track=sample.track)
    valid = compute_metric("answer_correctness", [scored_sample])
    stale = compute_metric("answer_correctness", [stale_sample])
    return {
        "matching_judgements": to_backend_result(valid, scope),
        "stale_judgements": to_backend_result(stale, scope),
        "stale_case_reason": (stale.detail or {})["cases"][0]["na_reason"],
    }


def main() -> None:
    retrieval = RetrievalSample(
        "r1",
        "QA-D1",
        "PRIVATE",
        ("A", "B"),
        {"A": 3, "B": 2},
        RetrieveResult([Chunk("A", "演示片段", 1)]),
        5,
    )
    refusal = compute_refusal(
        [
            AnswerSample(
                "q1",
                "QA-D4",
                "PRIVATE",
                "不可答题",
                QueryResult("无法回答", [], 0, 0, 0, refusal=True),
                refusal_present=True,
            ),
            AnswerSample(
                "q2",
                "QA-D4C",
                "PRIVATE",
                "可答题",
                QueryResult("有效答案", [], 0, 0, 0),
                refusal_present=True,
            ),
        ]
    )
    results = [
        compute_recall([retrieval], "QA-D1"),
        compute_ndcg([retrieval]),
        *refusal.values(),
        compute_stale_doc_rate(
            [DocMeta("old", "2026-01-01", True), DocMeta("new", "2026-10-20", True)],
            snapshot_at=datetime(2026, 10, 29, tzinfo=timezone.utc),
            total_document_count=2,
            scan_complete=True,
        ),
        compute_embedding_consistency(
            [
                {"collection_id": "a", "version_fingerprint": "v2"},
                {"collection_id": "b", "version_fingerprint": "v1"},
            ],
            current_fingerprint="v2",
            total_collection_count=2,
        ),
        compute_self_solve_rate([OutcomeSample("b1", "PRIVATE", "demo", True, False, False)]),
    ]
    print(
        json.dumps(
            {
                "notice": "合成材料演示，不是知识库实测或正式报告",
                "answer_correctness_flow": demo_answer_correctness(),
                "results": [
                    {
                        "metric": r.metric_code,
                        "value": r.value,
                        "sample_size": r.sample_size,
                        "na_reason": r.na_reason,
                        "reportable": (r.detail or {}).get("reportable"),
                    }
                    for r in results
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
