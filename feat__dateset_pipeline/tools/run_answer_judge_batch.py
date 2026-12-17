"""运行 87 道合成 QA-D5 题，使用公司网关真实判分。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, replace
from getpass import getpass
from pathlib import Path
from typing import Any
from uuid import uuid4

from demo_answer_judge import SyntheticProbe, synthetic_only

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.judge.answer_correctness import PROMPT_VERSION, AnswerCorrectnessJudge
from openkb_eval.judge.client import ChatCompletionsClient, JudgeError
from openkb_eval.metrics.answer_inputs import AnswerSample
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.common import Judgement
from openkb_eval.metrics.qa import compute_answer_correctness

# 每个虚构流程考查提交材料、期限、审批人三个要点。
POLICIES = (
    ("equipment reimbursement", "itemized receipt", 30, "finance manager"),
    ("library membership", "proof of address", 14, "library supervisor"),
    ("parking permit renewal", "vehicle registration", 21, "parking coordinator"),
    ("language course enrollment", "placement result", 7, "program coordinator"),
    ("conference room booking", "event agenda", 10, "facilities manager"),
    ("volunteer registration", "signed consent form", 12, "volunteer coordinator"),
    ("printing reimbursement", "supplier invoice", 15, "office manager"),
    ("museum workshop registration", "registration form", 8, "education coordinator"),
    ("garden plot renewal", "plot agreement", 20, "garden committee chair"),
    ("remote work application", "work schedule", 11, "department manager"),
    ("equipment locker renewal", "locker inventory form", 9, "site supervisor"),
    ("travel expense claim", "travel expense statement", 25, "travel manager"),
    ("archival reading room registration", "research description", 6, "archive coordinator"),
    ("community hall rental", "event plan", 18, "hall manager"),
    ("instructor training enrollment", "training request form", 13, "training lead"),
    ("bike storage permit", "bike registration form", 16, "transport coordinator"),
    ("studio access renewal", "studio access form", 17, "studio manager"),
    ("employee orientation enrollment", "enrollment form", 5, "onboarding coordinator"),
    ("equipment loan extension", "loan extension form", 19, "equipment supervisor"),
    ("translation reimbursement", "translation invoice", 23, "finance coordinator"),
    ("market stall booking", "stall layout plan", 22, "market manager"),
    ("reading group registration", "reading list", 4, "group organizer"),
    ("craft room reservation", "materials list", 24, "craft coordinator"),
    ("team event reimbursement", "expense summary", 26, "team manager"),
    ("music rehearsal booking", "rehearsal schedule", 3, "venue coordinator"),
    ("document storage request", "document inventory", 27, "records manager"),
    ("workshop fee refund", "payment confirmation", 28, "workshop coordinator"),
    ("sports court reservation", "booking form", 2, "sports center supervisor"),
    ("reference material purchase", "purchase request form", 32, "procurement manager"),
)


@dataclass(frozen=True)
class Fixture:
    case: EvalCase
    answer: str
    labels: tuple[str, str, str]
    expected_score: float


def build_fixtures() -> list[Fixture]:
    fixtures = []
    for process, document, days, approver in POLICIES:
        facts = (
            f"An applicant must submit the following document: {document}.",
            f"The submission deadline is exactly {days} calendar days after receiving the notice.",
            f"Approval from the {approver} is required.",
        )
        variants = (
            (
                "North",
                f"Get the {approver}'s approval and file the {document} within "
                f"{days} calendar days of receiving the notice.",
                ("covered", "covered", "covered"),
                1.0,
            ),
            (
                "Central",
                f"Submit the {document}. The deadline is exactly {days + 7} calendar days "
                "after receiving the notice.",
                ("covered", "contradicted", "untouched"),
                1 / 6,
            ),
            (
                "South",
                f"Do not submit the {document}. Approval is not required from the {approver}.",
                ("contradicted", "untouched", "contradicted"),
                0.0,
            ),
        )
        for office, answer, labels, expected_score in variants:
            case = EvalCase(
                f"synthetic-{len(fixtures) + 1:03d}",
                f"For the fictional {office} office, what document, filing deadline, "
                f"and approval are required for {process}?",
                gold_answer=" ".join(facts),
                key_facts=facts,
            )
            fixtures.append(Fixture(case, answer, labels, expected_score))
    return fixtures


class BatchSyntheticProbe(SyntheticProbe):
    def __init__(self, fixtures: list[Fixture]) -> None:
        super().__init__()
        self._answers = {fixture.case.question: fixture.answer for fixture in fixtures}

    def query_envelope(self, question: str, *, timeout_ms: int) -> dict[str, Any]:
        envelope = super().query_envelope(question, timeout_ms=timeout_ms)
        envelope["data"]["answer"] = self._answers[question]
        return envelope


def evaluate(fixtures: list[Fixture], client: ChatCompletionsClient) -> dict[str, Any]:
    task_id = f"synthetic-judge-{uuid4().hex}"
    plan = RunPlan(
        ResultScope(task_id, "demo-judge-adapter", "synthetic", "PUBLIC"),
        (DatasetSlice("QA-D5", "synthetic-87-v1", "PUBLIC", tuple(f.case for f in fixtures), "all"),),
        (MetricRun("answer_correctness", ("QA-D5",)),),
    )
    by_id = {f.case.case_id: f for f in fixtures}
    judge = AnswerCorrectnessJudge(client)
    rows: list[dict[str, Any]] = []
    initial_calls = client.judge_calls

    def judge_and_record(sample: AnswerSample) -> dict[str, Judgement]:
        fixture = by_id[sample.case_id]
        row: dict[str, Any] = {
            "case_id": sample.case_id,
            "question": sample.question,
            "gold_answer": sample.gold_answer,
            "probe_answer": sample.response.answer,
            "expected_score": fixture.expected_score,
            "facts": [
                {"text": fact, "expected": expected, "actual": None}
                for fact, expected in zip(sample.key_facts, fixture.labels)
            ],
            "actual_score": None,
            "matched": None,
            "error": None,
        }
        rows.append(row)
        print(f"[{len(rows)}/{len(fixtures)}] {sample.case_id}", file=sys.stderr, flush=True)
        try:
            judgements = judge(sample)
        except JudgeError as exc:
            row["error"] = str(exc)
            raise
        for fact in row["facts"]:
            fact["actual"] = judgements[fact["text"]].label
        row["model"] = next(iter(judgements.values())).judge_version
        row["actual_score"] = compute_answer_correctness(
            [replace(sample, fact_judgements=judgements)]
        ).value
        row["matched"] = all(f["actual"] == f["expected"] for f in row["facts"])
        return judgements

    result = run_batch(
        plan, BatchSyntheticProbe(fixtures),
        check_isolation=synthetic_only, judge_answer=judge_and_record,
    )
    judged = [row for row in rows if row["matched"] is not None]
    matched = sum(row["matched"] for row in judged)
    total_facts = sum(len(row["facts"]) for row in judged)
    matched_facts = sum(
        fact["actual"] == fact["expected"] for row in judged for fact in row["facts"]
    )
    return {
        "batch_status": result.status,
        "prompt_version": PROMPT_VERSION,
        "selected_cases": len(fixtures),
        "judged_cases": len(judged),
        "judge_calls": client.judge_calls - initial_calls,
        "matched_cases": matched,
        "matched_facts": matched_facts,
        "judged_facts": total_facts,
        "fact_agreement": matched_facts / total_facts if total_facts else None,
        "expected_batch_score": sum(f.expected_score for f in fixtures) / len(fixtures),
        "metric_result": result.results[0],
        "cases": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, choices=range(1, 88), default=87, metavar="1..87")
    parser.add_argument("--output", type=Path, default=Path("answer_judge_batch_report.json"))
    args = parser.parse_args()
    if args.output.exists():
        parser.error("报告文件已存在，请用 --output 指定一个新文件")
    args.output.parent.mkdir(parents=True, exist_ok=True)

    base_url = os.environ.get(
        "OPENKB_EVAL_JUDGE_BASE_URL", "https://model-api-v3.myaifast.com/maiya/v1"
    )
    model = os.environ.get("OPENKB_EVAL_JUDGE_MODEL", "deepseek-v4.1-flash")
    key = os.environ.get("OPENKB_EVAL_JUDGE_API_KEY") or getpass("Company API Key: ")
    try:
        client = ChatCompletionsClient(base_url=base_url, api_key=key, model=model)
    except JudgeError as exc:
        parser.error(str(exc))
    report = evaluate(build_fixtures()[:args.limit], client)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    errors = [row["error"] for row in report["cases"] if row["error"]]
    print(json.dumps({
        "batch_status": report["batch_status"],
        "selected_cases": report["selected_cases"],
        "judged_cases": report["judged_cases"],
        "judge_calls": report["judge_calls"],
        "matched_cases": report["matched_cases"],
        "fact_agreement": report["fact_agreement"],
        "batch_score": report["metric_result"]["value"],
        "expected_batch_score": report["expected_batch_score"],
        "judge_errors": errors,
        "report": str(args.output.resolve()),
    }, ensure_ascii=False, indent=2))
    return int(report["metric_result"]["value"] is None)


if __name__ == "__main__":
    raise SystemExit(main())
