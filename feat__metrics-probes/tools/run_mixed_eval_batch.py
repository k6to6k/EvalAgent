"""用 87 道合成题验证执行器，其中只有 9 道答案正确性题调用公司模型。"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from getpass import getpass
from pathlib import Path
from typing import Any
from uuid import uuid4

from demo_answer_judge import SyntheticProbe, synthetic_only
from run_answer_judge_batch import build_fixtures

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError
from openkb_eval.metrics.answer_inputs import AnswerSample
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.common import Judgement
from openkb_eval.metrics.retrieval import DATASET_CODES


class MixedProbe(SyntheticProbe):
    def __init__(self) -> None:
        super().__init__()
        self.mode = "greybox"
        self.capability = {
            "modes": ["greybox"], "probes": ["query", "retrieve"], "probe_version": "1.3.0"
        }
        self.retrieval: dict[str, list[str]] = {}
        self.answers: dict[str, tuple[str, bool]] = {}

    def query_envelope(self, question: str, *, timeout_ms: int) -> dict[str, Any]:
        answer, refusal = self.answers[question]
        envelope = super().query_envelope(question, timeout_ms=timeout_ms)
        envelope["data"].update(answer=answer, refusal=refusal)
        return envelope

    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
        return {
            "ok": True,
            "probe_version": "1.3.0",
            "data": {
                "chunks": [
                    {"doc_id": doc_id, "text": "Synthetic document", "score": 1 / (rank + 1)}
                    for rank, doc_id in enumerate(self.retrieval[query][:k])
                ],
                "latency_ms": 0,
            },
        }


def build_mixed_fixture():
    """只构造合成材料，不调用模型；HTTP服务和原批测脚本复用同一题集。"""
    probe = MixedProbe()
    cases: dict[str, list[EvalCase]] = {d: [] for d in (*DATASET_CODES, "QA-D4", "QA-D4C", "QA-D5")}
    metrics = [MetricRun(code, (dataset,)) for dataset, code in DATASET_CODES.items()]
    fixtures = build_fixtures()[:9]
    rows: dict[str, dict[str, Any]] = {}

    for dataset in DATASET_CODES:
        for index in range(12):
            case_id = f"{dataset}-{index + 1:02d}"
            question = f"Find the reference documents for synthetic case {case_id}."
            gold = (f"{case_id}-primary", f"{case_id}-secondary")
            matched = index % 3
            returned = list(gold[:matched]) or [f"{case_id}-unrelated"]
            probe.retrieval[question] = returned
            cases[dataset].append(EvalCase(
                case_id, question, gold, {gold[0]: 3, gold[1]: 2},
                hop_count=2 if index % 2 == 0 else 3,
                gold_chain_verified=dataset == "QA-D3",
                source_verified=dataset == "QA-D7",
                evaluation_k=(5, 10, 20)[index % 3] if dataset == "QA-D7" else None,
            ))
            rows[case_id] = {
                "dataset_id": dataset, "question": question, "gold_doc_ids": gold,
                "probe_doc_ids": returned, "expected_recall": matched / 2,
            }

    for dataset in ("QA-D4", "QA-D4C"):
        for index in range(15):
            case_id = f"{dataset}-{index + 1:02d}"
            question = f"Answer the fictional policy question {case_id}."
            # 每组安排 3 个错误行为，便于核对两个拒答指标。
            refusal = (index < 12) if dataset == "QA-D4" else (index < 3)
            answer = "" if refusal else "Here is the synthetic policy answer."
            probe.answers[question] = (answer, refusal)
            cases[dataset].append(EvalCase(case_id, question))
            rows[case_id] = {
                "dataset_id": dataset, "question": question,
                "expected_refusal": dataset == "QA-D4", "probe_refusal": refusal,
            }

    for fixture in fixtures:
        case = fixture.case
        cases["QA-D5"].append(case)
        probe.answers[case.question] = (fixture.answer, False)
        rows[case.case_id] = {
            "dataset_id": "QA-D5", "question": case.question, "gold_answer": case.gold_answer,
            "probe_answer": fixture.answer, "key_facts": case.key_facts,
            "expected_labels": fixture.labels, "actual_labels": None,
        }

    metrics.extend((
        MetricRun("ndcg", ("QA-D1",)),
        MetricRun("refusal_accuracy", ("QA-D4", "QA-D4C")),
        MetricRun("false_refusal_rate", ("QA-D4", "QA-D4C")),
        MetricRun("answer_correctness", ("QA-D5",)),
    ))
    plan = RunPlan(
        ResultScope(f"mixed-{uuid4().hex}", "demo-judge-adapter", "synthetic", "PUBLIC"),
        tuple(DatasetSlice(d, "synthetic-mixed-v1", "PUBLIC", tuple(c), "all")
              for d, c in cases.items()),
        tuple(metrics),
    )

    return plan, probe, cases, fixtures, rows


def evaluate(client: ChatCompletionsClient) -> dict[str, Any]:
    plan, probe, cases, fixtures, rows = build_mixed_fixture()
    judge_fixtures = {fixture.case.case_id: fixture for fixture in fixtures}
    judge = AnswerCorrectnessJudge(client)
    errors: list[dict[str, str]] = []
    initial_calls = client.judge_calls

    def judge_and_record(sample: AnswerSample) -> dict[str, Judgement]:
        print(f"调用模型 {client.judge_calls - initial_calls + 1}/9", file=sys.stderr, flush=True)
        try:
            decisions = judge(sample)
        except JudgeError as exc:
            errors.append({"case_id": sample.case_id, "error": str(exc)})
            raise
        row = rows[sample.case_id]
        row["actual_labels"] = [decisions[fact].label for fact in sample.key_facts]
        row["model"] = decisions[sample.key_facts[0]].judge_version
        row["labels_match"] = tuple(row["actual_labels"]) == judge_fixtures[sample.case_id].labels
        return decisions

    result = run_batch(plan, probe, check_isolation=synthetic_only, judge_answer=judge_and_record)
    expected = {
        **{code: 0.5 for code in DATASET_CODES.values()},
        "ndcg": (0 + 3 / (3 + 2 / math.log2(3)) + 1) / 3,
        "refusal_accuracy": 0.8,
        "false_refusal_rate": 0.2,
        "answer_correctness": sum(f.expected_score for f in fixtures) / len(fixtures),
    }
    metric_rows = []
    for metric in result.results:
        target = expected[metric["metric_id"]]
        value = metric["value"]
        metric_rows.append({
            **metric, "expected_value": target,
            "score_matches": value is not None and math.isclose(value, target, abs_tol=1e-12),
        })
    judged = [rows[f.case.case_id] for f in fixtures if rows[f.case.case_id]["actual_labels"]]
    return {
        "batch_id": result.batch_id, "batch_status": result.status,
        "selected_cases": sum(map(len, cases.values())),
        "dataset_counts": {d: len(c) for d, c in cases.items()},
        "judge_calls": client.judge_calls - initial_calls,
        "judged_cases": len(judged),
        "judge_matched_cases": sum(row["labels_match"] for row in judged),
        "judge_errors": errors, "metrics": metric_rows, "cases": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("mixed_eval_report.json"))
    args = parser.parse_args()
    if args.output.exists():
        parser.error("报告文件已存在，请用 --output 指定新文件")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    key = os.environ.get("OPENKB_EVAL_JUDGE_API_KEY") or getpass("Company API Key: ")
    try:
        client = ChatCompletionsClient(
            base_url=os.environ.get(
                "OPENKB_EVAL_JUDGE_BASE_URL", "https://model-api-v3.myaifast.com/maiya/v1"
            ),
            model=os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash"),
            api_key=key,
        )
    except JudgeError as exc:
        parser.error(str(exc))
    report = evaluate(client)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    summary = {k: v for k, v in report.items() if k not in {"cases", "metrics"}}
    summary["scores"] = [
        {k: m[k] for k in ("metric_id", "value", "expected_value", "score_matches")}
        for m in report["metrics"]
    ]
    summary["report"] = str(args.output.resolve())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return int(
        not all(m["score_matches"] for m in report["metrics"])
        or report["judge_matched_cases"] != 9
    )


if __name__ == "__main__":
    raise SystemExit(main())
