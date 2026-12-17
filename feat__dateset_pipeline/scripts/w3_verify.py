"""Generate a pending-review six-file demo and execute the week's read-only checks."""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.datasets import ledger as lg  # noqa: E402
from openkb_eval.datasets import manifest_reconcile as mr  # noqa: E402
from openkb_eval.datasets import s5_gate as gate  # noqa: E402
from openkb_eval.datasets import s5_samples as samples  # noqa: E402
from openkb_eval.datasets import schema_recheck as sr  # noqa: E402

LAYER_GROUPS = {
    "Schema": ("schema", "unit_id_uniqueness", "four_jsonl_links"),
    "防泄漏": ("leakage",),
    "配额与关联": ("quota", "derived_pairing"),
    "过程证据": ("policy", "evidence", "process_evidence", "s3", "s4", "signoff"),
    "防作弊": ("anti_cheat",),
    "独立抽样": ("sampling",),
    "交付": ("delivery",),
}


def save(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_cli(module: str, arguments: list[str]) -> dict[str, Any]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + environment.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", module, *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
    )
    return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def run_demo(output: Path) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=False)
    (output / "logs").mkdir()
    plan = samples.plan(sampling_source=gate.DEFAULT_SAMPLING_SOURCE)
    policy = samples.policy(checks=gate.KNOWN_CHECKS)
    directory = output / "pending_review_package"
    plan = gate.replace_plan(plan, delivery_dir=str(directory))
    request = gate.ReleaseRequest(samples.BATCH, plan, policy)
    gate.write_delivery_package(directory, request)
    checks = []
    package_check = sr.recheck_package(directory).as_dict()
    save(output / "logs/schema_package.json", package_check)
    reconciliation = mr.reconcile(
        directory, quotas={plan.dataset: 20}, plan={plan.dataset: len(plan.units)}
    ).as_dict()
    save(output / "logs/manifest_reconciliation.json", reconciliation)
    checks.append(
        {
            "check": "pending_package",
            "passed": package_check["status"] != "failed"
            and reconciliation["checks"]["实物文件"]["status"] == "passed"
            and reconciliation["checks"]["唯一题数"]["status"] == "passed"
            and reconciliation["checks"]["审核引用"]["status"] == "missing",
        }
    )

    database = output / "mock_ledger.sqlite"
    seed = lg.BatchRecord(
        "W3-MOCK-SEED",
        "released",
        dataset="QA-D1",
        version="1.0.0",
        units=(lg.make_unit("QA-D1", 1, content="seed"),),
        review=lg.mock_review("w3-demo"),
    )
    with lg.Ledger(database) as ledger:
        ledger.submit(seed, quotas={"QA-D1": 20}, mode="mock")
    revision = dataclasses.replace(
        seed,
        batch_id="W3-MOCK-REVISION",
        version="2.0.0",
        previous_version="1.0.0",
        change_kind="gold_revision",
        retire_unit_ids=("QA-D1-0001",),
        units=(lg.make_unit("QA-D1", 1, content="revised"),),
    )
    conflict = dataclasses.replace(
        seed,
        batch_id="W3-MOCK-CONFLICT",
        version="1.1.0",
        previous_version="1.0.0",
        change_kind="expand",
    )
    for name, record, expected in (
        ("replay", seed, 0),
        ("conflict", conflict, 1),
        ("revision", revision, 0),
    ):
        path = output / f"{name}.json"
        save(path, dataclasses.asdict(record))
        result = run_cli(
            "openkb_eval.datasets.unit_id_check_cli",
            ["--batch", str(path), "--ledger", str(database)],
        )
        save(output / "logs" / f"unit_ids_{name}.json", result)
        checks.append({"check": f"unit_ids_{name}", "passed": result["exit_code"] == expected})
    with lg.Ledger(database) as ledger:
        checks.append(
            {
                "check": "ledger_unchanged",
                "passed": ledger.effective_total() == 1 and len(ledger.history()) == 1,
            }
        )

    materials = dataclasses.replace(
        samples.anti_cheat_materials(plan.units), hidden_set_authorized=True
    )
    with gate.S5Gate(
        output / "gate",
        leak_baseline=samples.baseline(),
        license_evidence=samples.license_evidence(plan.units),
        validation=samples.testing_trust(),
    ) as engine:
        engine.with_review_materials(plan, anti_cheat=materials)
        snapshot = engine.current_content_sha256(request)
        payloads = samples.evidence_files(
            plan.units, snapshot, samples.EvidenceOptions(sampling_source=policy.sampling_source)
        )
        sampler = plan.sampling_draw
        assert sampler is not None
        sampling_seed = gate.scope_sha256(
            {
                "content_sha256": snapshot,
                "sampling_source": sampler.source,
                "rate": policy.s4_sample_rate,
            }
        )
        ordered = sorted(str(unit["unit_id"]) for unit in plan.units)
        sampled = [ordered[index] for index in sampler.draw(sampling_seed, len(ordered))]
        s4 = {
            key: value
            for key, value in payloads["s4"].items()
            if key not in ("payload_sha256", "signature")
        }
        s4["sampled_unit_ids"] = sampled
        payloads["s4"] = gate.sign_evidence(s4, samples.ISSUER_SECRETS["s4-reviewer"])
        evidence = output / "evidence" / samples.BATCH
        evidence.mkdir(parents=True)
        for stage, payload in payloads.items():
            save(evidence / f"{stage}.json", payload)
        source = gate.FileEvidenceSource(evidence.parent)
        report = engine.run(request, source)
        save(output / "logs/s5_mock_readonly.json", report.to_dict())
        by_layer = {item["layer"]: item for item in report.checks}
        grouped = []
        for title, layers in LAYER_GROUPS.items():
            entries = [by_layer[name] for name in layers if name in by_layer]
            missing_checks = [name for name in layers if name not in by_layer]
            grouped.append(
                {
                    "layer": title,
                    "status": "passed"
                    if entries
                    and not missing_checks
                    and all(item["status"] in ("passed", "not_applicable") for item in entries)
                    else "blocked",
                    "checks": entries,
                    "missing_checks": missing_checks,
                }
            )
        save(
            output / "seven_layers.json",
            {
                "mode": "mock",
                "release_authorized": report.release_authorized,
                "groups": grouped,
                "reasons": report.reasons,
            },
        )
        checks.append(
            {
                "check": "seven_layers_mock",
                "passed": all(item["status"] == "passed" for item in grouped)
                and not report.release_authorized,
            }
        )
        failing = copy.deepcopy(
            {
                key: value
                for key, value in payloads["s3"].items()
                if key not in ("payload_sha256", "signature")
            }
        )
        failing["units"][0]["verdict"] = "fail"
        failing["candidate_results"][0] = "fail"
        save(
            evidence / "s3.json", gate.sign_evidence(failing, samples.ISSUER_SECRETS["s3-reviewer"])
        )
        rejected = engine.run(request, source)
        save(output / "logs/s5_s3_negative.json", rejected.to_dict())
        checks.append(
            {
                "check": "s3_negative",
                "passed": any(
                    item["layer"] == "s3" and item["status"] == "failed" for item in rejected.checks
                ),
            }
        )
        save(evidence / "s3.json", payloads["s3"])
        calls = 0

        def failing_sampler(seed: str, count: int) -> list[int]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("W3 sampling second-call test")
            return sampler.draw(seed, count)

        engine.sampling = gate.IndependentSampling(sampler.source, failing_sampler)
        failed_sampling = engine.run(request, source)
        save(output / "logs/s5_sampling_negative.json", failed_sampling.to_dict())
        checks.append(
            {
                "check": "sampling_negative",
                "passed": any(
                    item["layer"] == "sampling" and item["status"] == "failed"
                    for item in failed_sampling.checks
                ),
            }
        )
        engine.sampling = sampler
        recovered = engine.run(request, source)
        save(output / "logs/s5_sampling_recovered.json", recovered.to_dict())
        recovered_layers = {item["layer"]: item["status"] for item in recovered.checks}
        checks.append(
            {
                "check": "sampling_recovered",
                "passed": recovered_layers.get("sampling") == "passed"
                and recovered_layers.get("s3") == "passed",
            }
        )
    result = {
        "mode": "mock",
        "release_authorized": False,
        "formal_units_added": 0,
        "pending_review_units": len(plan.units),
        "checks": checks,
        "passed": all(item["passed"] for item in checks),
    }
    save(output / "result.json", result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="新的输出目录")
    args = parser.parse_args(argv)
    try:
        report = run_demo(args.out.resolve())
    except (OSError, ValueError, gate.GateError, lg.LedgerError) as error:
        print(json.dumps({"status": "input_error", "error": str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
