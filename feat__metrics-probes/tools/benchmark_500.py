"""AC-08 / AC-09 单数据集两轮基准。合成结果仅用于自检。"""

import argparse
import hashlib
import json
import math
import random
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

import psutil
from demo_engine import DemoClient, demo_plan, synthetic_only

from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.resources import ResourceCatalog, metric_requests
from openkb_eval.engine.runner import EvalCase, run_batch
from openkb_eval.judge.client import fixed_sampling
from openkb_eval.report.center import generate
from openkb_eval.report.export import render


class Synthetic(DemoClient):
    def retrieve_envelope(self, query: str, k: int, *, timeout_ms: int) -> dict:
        data = super().retrieve_envelope(query, k, timeout_ms=timeout_ms)
        i = int(query.split()[-1])
        data["data"]["chunks"][0]["doc_id"] = f"doc-{i}" if i % 10 else "other"
        return data


def setup(manifest, request):
    task = "bench_" + uuid4().hex
    if manifest:
        return ResourceCatalog.from_manifest(manifest).setup_request(task, request)
    plan = demo_plan(task)
    cases = tuple(
        EvalCase(f"q-{i}", f"合成查询 {i}", (f"doc-{i}",), {f"doc-{i}": 3}) for i in range(500)
    )
    return (
        replace(plan, datasets=(replace(plan.datasets[0], cases=cases),)),
        Synthetic(),
        dict(check_isolation=synthetic_only, material_origin="synthetic"),
    )


def peak_rss():
    if sys.platform == "win32":
        return psutil.Process().memory_info().peak_wset
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (
        1 if sys.platform == "darwin" else 1024
    )


def compare(rows):
    a, b = rows
    if (
        not a["scores"]
        or a["scores"].keys() != b["scores"].keys()
        or a["input_sha256"] != b["input_sha256"]
        or a.get("judge") != b.get("judge")
        or a.get("units") != b.get("units")
        or a.get("material_origin") != b.get("material_origin")
        or a.get("scoring") != b.get("scoring")
        or a.get("counts") != b.get("counts")
    ):
        raise ValueError("两轮输入、裁判、样本量或指标不一致")
    diff = {k: abs(v - b["scores"][k]) * 100 for k, v in a["scores"].items()}
    return diff, dict(
        duration=all(r["seconds"] <= 7200 for r in rows),
        repeatability=max(diff.values()) <= 1 + 1e-10,
        rss=all(r["rss_bytes"] <= 4 * 1024**3 for r in rows),
        writes=all(r["write_bytes"] <= 2 * 1024**3 for r in rows),
    )


class MeteredStore(ResultStore):
    """单线程跑批同步落库，单列建库和保存批次期间的 I/O。"""

    def __init__(self, path):
        self.proc = psutil.Process()
        start = self.proc.io_counters().write_bytes
        super().__init__(path)
        self.database_bytes = self.proc.io_counters().write_bytes - start

    def save_run(self, run):
        start = self.proc.io_counters().write_bytes
        super().save_run(run)
        self.database_bytes += self.proc.io_counters().write_bytes - start


def benchmark(folder, manifest=None, request=None):
    folder.mkdir(parents=True, exist_ok=False)
    rows = []
    proc = psutil.Process()
    for _ in range(2):
        random.seed(42)
        start = time.perf_counter()
        written = proc.io_counters().write_bytes
        store = MeteredStore(folder / "batches.sqlite3")
        plan, client, options = setup(manifest, request)
        if (
            len(plan.datasets) != 1
            or len({c.case_id for c in plan.datasets[0].cases}) != 500
            or len(plan.datasets[0].cases) != 500
            or plan.datasets[0].sampling_strategy != "all"
            or plan.datasets[0].source_kind != "cases"
        ):
            raise ValueError("需要单套全量500道不同题目")
        ds = plan.datasets[0]
        expected = {m.metric_id for m in metric_requests(plan.datasets)}
        if {m.metric_id for m in plan.metrics} != expected:
            raise ValueError("完整跑批不得跳过适用指标")
        if options.get("t0_safety_replay") is not None:
            raise ValueError("历史回放不能用于性能基准")
        payload = asdict(plan)
        payload["scope"].pop("task_id")
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()
        if rows and rows[0]["input_sha256"] != fingerprint:
            raise ValueError("两轮输入不一致")
        with fixed_sampling() as sampling:
            result = run_batch(plan, client, result_store=store, **options)
        counts, units, intervals, scoring = {}, {}, {}, {}
        scores = {}
        for item in result.results:
            v = item["value"]
            if (
                item["coverage"]["selected_count"] != 500
                or not item["coverage"]["complete"]
                or item["sample"]["valid_count"] <= 0
                or item["unit"] not in ("ratio", "auc")
                or type(v) not in (float, int)
                or not math.isfinite(v)
                or not 0 <= v <= 1
            ):
                raise ValueError(f"{item['metric_id']} 未完整覆盖 500 题或缺有效可比结果")
            provenance = item["provenance"]
            scoring[item["metric_id"]] = {
                key: provenance.get(key)
                for key in (
                    "probe_version",
                    "registry_version",
                    "scoring_version",
                    "prompt_versions",
                    "judge_versions",
                    "detector_version",
                    "refusal_rule_version",
                )
            }
            if provenance.get("judge_participation") and not sampling.requests:
                raise ValueError("未捕获外部裁判采样参数，无法认定为固定采样基准")
            counts[item["metric_id"]] = item["sample"]["valid_count"]
            units[item["metric_id"]] = item["unit"]
            intervals[item["metric_id"]] = item["confidence_interval"]
            scores[item["metric_id"]] = v
        if (
            result.status != "completed"
            or set(scores) != expected
            or len(result.results) != len(expected)
        ):
            raise ValueError("跑批不完整")
        rows.append(
            dict(
                batch_id=result.batch_id,
                adapter=plan.scope.adapter_id,
                dataset=ds.dataset_id,
                version=ds.version,
                input_sha256=fingerprint,
                seconds=time.perf_counter() - start,
                rss_bytes=peak_rss(),
                write_bytes=proc.io_counters().write_bytes - written - store.database_bytes,
                database_phase_bytes=store.database_bytes,
                scores=scores,
                scoring=scoring,
                counts=counts,
                units=units,
                intervals=intervals,
                judge_requests=sampling.requests,
                judge=dict(
                    seed=sampling.seed,
                    temperature=sampling.temperature,
                    requested=sorted(sampling.requested),
                    models=sorted(sampling.models),
                ),
                material_origin=options.get("material_origin"),
            )
        )
    diff, checks = compare(rows)
    start = time.perf_counter()
    doc = generate(store, "R2", rows[-1]["batch_id"])
    (folder / "R2.md").write_bytes(render(doc, "markdown"))
    seconds = time.perf_counter() - start
    checks["weekly"] = seconds <= 60
    report = dict(
        source="registered" if manifest else "synthetic",
        environment=dict(
            cpu_logical=psutil.cpu_count(),
            memory_bytes=psutil.virtual_memory().total,
            python=sys.version.split()[0],
            platform=sys.platform,
        ),
        requires_interval_review=[k for k, v in diff.items() if v > 1 + 1e-10],
        cases_per_round=500,
        seed=42,
        runs=rows,
        difference_pp=diff,
        weekly_seconds=seconds,
        checks=checks,
        measurement="单进程累计峰值RSS；写入量扣除同步建库与写库阶段，题库只读；非甲方验收结论",
    )
    (folder / "performance.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--synthetic", action="store_true")
    mode.add_argument("--resources", type=Path)
    p.add_argument("--request", type=Path)
    p.add_argument("--output", type=Path, default=Path("runs") / ("bench-" + uuid4().hex[:10]))
    args = p.parse_args()
    if bool(args.resources) != bool(args.request):
        p.error("真实资源须同时提供 --resources 和 --request")
    req = json.loads(args.request.read_text(encoding="utf-8-sig")) if args.request else None
    if req and set(req) - {"adapter_id", "dataset_ids", "dataset_versions", "metric_ids"}:
        p.error("请求仅接受适配器、题库、版本及指标")
    report = benchmark(args.output, args.resources, req)
    print(args.output, report["checks"])
    sys.exit(int(not all(report["checks"].values())))
