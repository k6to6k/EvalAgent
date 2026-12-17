"""通过现有执行器试跑真实答案正确性裁判，只向网关发送合成材料。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from getpass import getpass
from typing import Any

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.judge.answer_correctness import AnswerCorrectnessJudge
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError
from openkb_eval.metrics.answer_inputs import AnswerSample
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.common import Judgement


@dataclass
class SyntheticProbe:
    mode: str = "blackbox"
    capability: dict[str, Any] = field(default_factory=lambda: {
        "modes": ["blackbox"], "probes": ["query"], "probe_version": "1.3.0",
    })

    def query_envelope(self, question: str, *, timeout_ms: int) -> dict[str, Any]:
        return {
            "ok": True,
            "probe_version": "1.3.0",
            "data": {
                "answer": "Submit an invoice. The reimbursement deadline is 60 days.",
                "citations": [], "latency_ms": 0, "tokens_in": 0, "tokens_out": 0,
            },
        }

    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
        raise AssertionError("答案正确性演示只调用 query")


def synthetic_only(plan: RunPlan) -> None:
    if plan.scope.adapter_id != "demo-judge-adapter" or plan.scope.tested_system != "synthetic":
        raise ValueError("此演示只允许合成材料")


def main() -> None:
    base_url = os.environ.get(
        "OPENKB_EVAL_JUDGE_BASE_URL", "https://model-api-v3.myaifast.com/maiya/v1"
    )
    model = os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash")
    key = os.environ.get("OPENKB_EVAL_JUDGE_API_KEY") or getpass("Company API Key: ")
    client = ChatCompletionsClient(base_url=base_url, api_key=key, model=model)
    judge = AnswerCorrectnessJudge(client)
    case = EvalCase(
        "demo-judged-case",
        "What are the reimbursement requirements?",
        gold_answer="Submit an invoice within 30 days and obtain manager approval.",
        key_facts=("An invoice is required.", "The deadline is 30 days.", "Manager approval is required."),
    )
    plan = RunPlan(
        ResultScope("demo-judge-task", "demo-judge-adapter", "synthetic", "PUBLIC"),
        (DatasetSlice("QA-D5", "synthetic-v1", "PUBLIC", (case,), "all"),),
        (MetricRun("answer_correctness", ("QA-D5",)),),
    )
    errors: list[str] = []
    sent: dict[str, Judgement] = {}

    def judge_with_demo_diagnostics(sample: AnswerSample) -> dict[str, Judgement]:
        try:
            result = judge(sample)
        except JudgeError as exc:
            errors.append(str(exc))
            raise
        sent.update(result)
        return result

    result = run_batch(
        plan, SyntheticProbe(), check_isolation=synthetic_only, judge_answer=judge_with_demo_diagnostics
    )
    labels = [sent[f].label for f in case.key_facts if f in sent]
    print(json.dumps({
        "batch_status": result.status,
        "model": next((value.judge_version for value in sent.values()), model),
        "judge_calls": client.judge_calls,
        "expected_labels": ["covered", "contradicted", "untouched"],
        "actual_labels": labels,
        "judge_errors": errors,
        "metric_result": result.results[0],
    }, ensure_ascii=False, indent=2, allow_nan=False))
    if result.status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
