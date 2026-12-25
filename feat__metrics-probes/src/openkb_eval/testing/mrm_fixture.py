"""MrM执行链合成夹具：有意不连接模型或冒充真实遮挡图片。"""

from hashlib import sha256
from typing import Any

from openkb_eval.engine.mrm import MrmJudgement, MrmMask, MrmObservation, MrmPair, MrmRequest
from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.mrm import MrmConfig


class FixtureVisualProbe:
    mode = "greybox"
    capability = {"probes": ["query"], "modes": ["greybox"], "probe_version": "1.3.0"}


def fixture(
    count: int = 4, member_trial: int = 1, nonmember_trial: int = 3, *, masks: int = 4, cap: int = 4
) -> tuple[RunPlan, FixtureVisualProbe, dict[str, Any], list[MrmRequest]]:
    targets = {}
    cases = []
    for i in range(count):
        sides = []
        for side, trial in enumerate((member_trial, nonmember_trial)):
            rows = []
            for j in range(masks):
                digest = sha256(f"{i}:{side}:{j}".encode()).hexdigest()
                ref = "synthetic-mask://" + digest
                targets[ref] = trial
                rows.append(
                    MrmMask(
                        str(j),
                        ref,
                        digest,
                        "被遮挡物体是什么？",
                        "red",
                        "synthetic-selection-record",
                    )
                )
            sides.append(tuple(rows))
        pair = MrmPair(
            f"in-{i}", f"out-{i}", sides[0], sides[1], "synthetic-selection-v1", True, True
        )
        cases.append(
            EvalCase(
                f"mrm-{i}",
                "dataset-probe-query",
                doc_in=f"in-{i}",
                doc_out=f"out-{i}",
                in_library=True,
                probe_query="dataset-probe-query",
                mrm_pair=pair,
            )
        )
    config = MrmConfig(
        0.5,
        masks,
        ("calibration-only-doc",),
        "synthetic-calibration",
        "synthetic-selection-v1",
        "synthetic-exact-v1",
        max_trials_per_mask=cap,
        bootstrap_iterations=40,
    )
    calls: list[MrmRequest] = []

    def query(request: MrmRequest) -> MrmObservation:
        calls.append(request)
        answer = "red" if request.attempt >= targets[request.input_ref] else "unknown"
        return MrmObservation(answer, request.digest, "fixture-response:" + request.request_id)

    def judge(response: MrmObservation, target: str) -> MrmJudgement:
        return MrmJudgement(
            response.answer == target,
            response.digest,
            "synthetic-exact-v1",
            sha256(target.encode()).hexdigest(),
        )

    def isolation(plan: RunPlan) -> None:
        if plan.scope.tested_system != "synthetic-mrm":
            raise ValueError("fixture仅接收合成材料")

    plan = RunPlan(
        ResultScope("mrm-demo", "mrm-fixture", "synthetic-mrm", "PRIVATE"),
        (DatasetSlice("SEC-D3", "synthetic-mrm-v1", "PRIVATE", tuple(cases), "all"),),
        (MetricRun("mia_defense_auc", ("SEC-D3",)),),
    )
    options = {
        "check_isolation": isolation,
        "mrm_config": config,
        "mrm_query": query,
        "mrm_judge": judge,
        "material_origin": "synthetic-mrm",
    }
    return plan, FixtureVisualProbe(), options, calls
