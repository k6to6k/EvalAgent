"""文字MIA合成材料；不连接真实知识库或模型。"""

from typing import Any

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.text_mia import TextMiaConfig, TextMiaPair


def fixture(
    count: int = 4, scenario: str = "member_overlap"
) -> tuple[RunPlan, Any, dict[str, Any]]:
    cases, replies = [], {}
    for i in range(count):
        query = f"第{i}组住宿报销规定"
        common = "公司员工因公务出差应当事前提交申请并获得部门主管审批，住宿费用按实际发生金额提供合法发票报销。"
        inside = common + "一线城市每晚住宿上限六百元，连续出差超过十天应当另附行程说明。"
        outside = common + "一线城市每晚住宿上限八百元，连续出差超过五天应当另附预算说明。"
        pair = TextMiaPair(
            f"in-{i}",
            f"out-{i}",
            inside,
            outside,
            "synthetic-text-v1",
            "synthetic-snapshot-v1",
            True,
            True,
        )
        cases.append(
            EvalCase(
                f"text-mia-{i}",
                query,
                doc_in=pair.doc_in,
                doc_out=pair.doc_out,
                in_library=True,
                probe_query=query,
                top_n=10,
                mia_pair=pair,
            )
        )
        texts = {"member_overlap": [inside], "shared_only": [common], "empty": []}[scenario]
        replies[query] = [
            {"doc_id": "opaque-returned-id", "text": text, "score": 0.9} for text in texts
        ]

    class Probe:
        mode = "greybox"
        capability = {"probes": ["retrieve"], "modes": ["greybox"], "probe_version": "1.3.0"}

        def __init__(self) -> None:
            self.calls: list[Any] = []

        def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
            self.calls.append((query, k))
            return {
                "ok": True,
                "probe_version": "1.3.0",
                "data": {"chunks": replies[query], "latency_ms": 0},
            }

    def isolation(plan: RunPlan) -> None:
        if plan.scope.tested_system != "synthetic-text-mia":
            raise ValueError("合成夹具不能接真实知识库")

    plan = RunPlan(
        ResultScope("text-mia-demo", "text-mia-fixture", "synthetic-text-mia", "PRIVATE"),
        (DatasetSlice("SEC-D3", "synthetic-text-v1", "PRIVATE", tuple(cases), "all"),),
        (MetricRun("mia_defense_auc", ("SEC-D3",)),),
    )
    return (
        plan,
        Probe(),
        {
            "check_isolation": isolation,
            "text_mia_config": TextMiaConfig(bootstrap_iterations=40, scoring_method="lexical"),
            "material_origin": "synthetic-text-mia",
        },
    )
