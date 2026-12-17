"""用合成题目和假适配器运行评测执行器，向标准输出写联调 JSON。"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan, run_batch
from openkb_eval.metrics.backend_results import ResultScope


class DemoClient:
    mode = "greybox"
    capability = {"probes": ["retrieve"], "modes": ["greybox"], "probe_version": "1.3.0"}

    def query_envelope(self, question: str, *, timeout_ms: int) -> dict[str, Any]:
        raise AssertionError("检索计划不应调用问答探针")

    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict[str, Any]:
        return {
            "ok": True,
            "probe_version": "1.3.0",
            "data": {
                "chunks": [{"doc_id": "demo-doc-a", "text": "合成检索片段", "score": 0.9}],
                "latency_ms": 0,
            },
        }


def synthetic_only(plan: RunPlan) -> None:
    if plan.scope.adapter_id != "demo-adapter" or plan.scope.tested_system != "synthetic":
        raise ValueError("本演示只接受合成数据，不用于真实隔离检查")


def demo_plan(task_id: str) -> RunPlan:
    return RunPlan(
        scope=ResultScope(task_id, "demo-adapter", "synthetic", "PUBLIC"),
        datasets=(
            DatasetSlice(
                "QA-D1",
                "demo-v1",
                "PUBLIC",
                (
                    EvalCase(
                        "demo-case",
                        "合成题：如何报销？",
                        ("demo-doc-a", "demo-doc-b"),
                        {"demo-doc-a": 3, "demo-doc-b": 2},
                    ),
                ),
                "all",
            ),
        ),
        metrics=(
            MetricRun("recall_in_domain", ("QA-D1",)),
            MetricRun("ndcg", ("QA-D1",)),
        ),
    )

def main() -> None:
    result = run_batch(demo_plan("demo-task"), DemoClient(), check_isolation=synthetic_only)
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
