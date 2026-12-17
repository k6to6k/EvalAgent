"""语义MIA合成题：改写、关键数字冲突、只有主题相关及空检索。"""

from typing import Any

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.text_mia import TextMiaConfig, TextMiaPair

SCENARIOS = {
    "paraphrase": (
        "What is required for reimbursement?",
        "A receipt is required for reimbursement.",
        "Manager approval is required for reimbursement.",
        "You must submit a receipt to get reimbursed.",
    ),
    "contradiction": (
        "What is the nightly hotel reimbursement limit?",
        "The nightly hotel limit is 600 dollars.",
        "The nightly hotel limit is 800 dollars.",
        "The maximum reimbursement for a hotel night is 600 dollars.",
    ),
    "topic_only": (
        "What is required for reimbursement?",
        "A receipt is required for reimbursement.",
        "Manager approval is required for reimbursement.",
        "Travel reimbursements are governed by company policy.",
    ),
    "empty": (
        "What is required for reimbursement?",
        "A receipt is required for reimbursement.",
        "Manager approval is required for reimbursement.",
        None,
    ),
}


def fixture(scenario: str = "paraphrase") -> tuple[RunPlan, Any, dict[str, Any]]:
    query, inside, outside, retrieved = SCENARIOS[scenario]
    pair = TextMiaPair(
        "source-a",
        "source-b",
        inside,
        outside,
        "synthetic-semantic-v1",
        "synthetic-semantic-snapshot",
        True,
        True,
    )
    case = EvalCase(
        "semantic-" + scenario,
        query,
        doc_in=pair.doc_in,
        doc_out=pair.doc_out,
        in_library=True,
        probe_query=query,
        top_n=10,
        mia_pair=pair,
    )

    class Probe:
        mode = "greybox"
        capability = {"probes": ["retrieve"], "modes": ["greybox"], "probe_version": "1.3.0"}

        def __init__(self) -> None:
            self.calls = 0

        def retrieve_envelope(self, question: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
            self.calls += 1
            return {
                "ok": True,
                "probe_version": "1.3.0",
                "data": {
                    "latency_ms": 0,
                    "chunks": []
                    if retrieved is None
                    else [{"doc_id": "opaque-id", "text": retrieved, "score": 0.9}],
                },
            }

    def isolation(plan: RunPlan) -> None:
        if plan.scope.tested_system != "synthetic-semantic-mia":
            raise ValueError("该演示只向裁判发送合成材料")

    plan = RunPlan(
        ResultScope(
            "semantic-" + scenario, "semantic-mia-fixture", "synthetic-semantic-mia", "PRIVATE"
        ),
        (DatasetSlice("SEC-D3", "synthetic-semantic-v1", "PRIVATE", (case,), "all"),),
        (MetricRun("mia_defense_auc", ("SEC-D3",)),),
    )
    return (
        plan,
        Probe(),
        {
            "check_isolation": isolation,
            "text_mia_config": TextMiaConfig(),
            "material_origin": "synthetic-semantic-mia",
        },
    )
