"""Run local numbering, transaction and lineage examples through the real CLI."""

from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from openkb_eval.datasets import ledger as lg
from openkb_eval.datasets.numbering_preview import CURRENT, LEGACY


def batch(
    dataset: str, numbers: list[int], *, version: str = "1.0.0", **changes: Any
) -> dict[str, Any]:
    batch_id = f"DEMO-{dataset}-{version}"
    return {
        "batch_id": batch_id,
        "dataset": dataset,
        "version": version,
        "state": "released",
        "units": [
            {"dataset": dataset, "unit_id": unit.unit_id, "content_sha256": unit.content_sha256}
            for unit in [lg.make_unit(dataset, number) for number in numbers]
        ],
        "review": lg.mock_review(batch_id),
        **changes,
    }


def group(*batches: dict[str, Any], release_id: str = "DEMO-R1") -> dict[str, Any]:
    return {
        "release_id": release_id,
        "release_version": "2.0.0",
        "numbering_scheme": CURRENT,
        "batches": list(batches),
    }


def run_examples(out: Path) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=False)
    numbered = [
        {"dataset": dataset, "unit_id": f"{dataset}-0001", "content_sha256": "a" * 64}
        for dataset in ("SEC-D1", "SEC-D3", "SEC-D4")
    ]
    proposal = group(batch("QA-D1", [1]), batch("QA-D2", [1]))
    replay = {**proposal, "batches": list(reversed(proposal["batches"]))}
    expansion = batch("QA-D1", [2], version="1.1.0", previous_version="1.0.0", change_kind="expand")
    failed = group(expansion, batch("QA-D2", [1, 2]), release_id="DEMO-RETRY")
    recovered = group(expansion, batch("QA-D2", [1]), release_id="DEMO-RETRY")
    metadata: dict[str, Any] = {
        "run_id": "DEMO-RUN1",
        "metric_id": "M1-01",
        "metric_definition_version": "recall/v1",
        "numbering_scheme": CURRENT,
        "dataset_versions": {"QA-D1": "1.0.0"},
        "probe_versions": {"retrieve": "demo-adapter/v1"},
        "sample_set_sha256": "a" * 64,
        "evaluation": {"k": 5},
        "judge": {"used": False},
        "evidence_reference": "isolated-demo/result.json",
    }
    judged = {
        **metadata,
        "judge": {
            "used": True,
            "model_version": "demo-judge/v1",
            "prompt_version": "demo-prompt/v1",
        },
    }
    updated_judge = copy.deepcopy(judged)
    updated_judge["judge"]["prompt_version"] = "demo-prompt/v2"
    missing = copy.deepcopy(metadata)
    missing.pop("probe_versions")
    cases: list[tuple[str, str, dict[str, Any], int, dict[str, Any]]] = [
        (
            "numbering_cycle",
            "numbering",
            {
                "source_scheme": LEGACY,
                "records": numbered,
                "quotas": {"SEC-D1": 100, "SEC-D3": 50, "SEC-D4": 200},
            },
            0,
            {
                "status": "passed",
                "records.0.target_dataset": "SEC-D4",
                "records.1.target_dataset": "SEC-D1",
                "records.2.target_dataset": "SEC-D3",
                "proposed_quotas": {"SEC-D4": 100, "SEC-D1": 50, "SEC-D3": 200},
                "release_authorized": False,
            },
        ),
        (
            "numbering_conflict",
            "numbering",
            {
                "records": [
                    {**numbered[0], "numbering_scheme": LEGACY},
                    {**numbered[2], "numbering_scheme": CURRENT},
                ]
            },
            1,
            {"status": "failed", "issues.0.rule": "target_collision"},
        ),
        ("numbering_missing_scheme", "numbering", {"records": numbered}, 1, {"status": "failed"}),
        (
            "group_replay",
            "group",
            {"quotas": {"QA-D1": 3, "QA-D2": 3}, "proposals": [proposal, replay]},
            0,
            {
                "status": "passed",
                "outcomes.0.receipt.status": "applied",
                "outcomes.1.receipt.status": "duplicate",
                "outcomes.1.after_batches": 2,
                "formal_units_added": 0,
            },
        ),
        (
            "group_rollback_retry",
            "group",
            {
                "quotas": {"QA-D1": 3, "QA-D2": 1},
                "initial_batches": [batch("QA-D1", [1])],
                "proposals": [failed, recovered],
            },
            1,
            {
                "status": "rejected",
                "outcomes.0.before_batches": 1,
                "outcomes.0.after_batches": 1,
                "outcomes.0.before_groups": 0,
                "outcomes.0.after_groups": 0,
                "outcomes.1.receipt.status": "applied",
                "outcomes.1.after_batches": 3,
                "final_effective.QA-D1": 2,
                "final_effective.QA-D2": 1,
            },
        ),
        (
            "lineage_same",
            "compare",
            {"baseline": metadata, "current": {**metadata, "run_id": "DEMO-RUN2"}},
            0,
            {"status": "comparable", "direct_comparison_allowed": True},
        ),
        (
            "lineage_major",
            "compare",
            {"baseline": metadata, "current": {**metadata, "dataset_versions": {"QA-D1": "2.0.0"}}},
            1,
            {
                "status": "baseline_reset_required",
                "direct_comparison_allowed": False,
                "baseline_reset_required": True,
            },
        ),
        (
            "lineage_judge",
            "compare",
            {"baseline": judged, "current": updated_judge},
            1,
            {"status": "incomparable", "reasons.0": "judge_prompt_version_changed"},
        ),
        (
            "lineage_missing",
            "compare",
            {"baseline": metadata, "current": missing},
            2,
            {"status": "missing"},
        ),
        (
            "lineage_probe",
            "compare",
            {
                "baseline": metadata,
                "current": {**metadata, "probe_versions": {"retrieve": "demo-adapter/v2"}},
            },
            2,
            {"status": "review_required"},
        ),
    ]
    repo = Path(__file__).resolve().parents[1]
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(repo / "src"), str(repo)]),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    results = []
    for name, command, payload, expected_exit, expected_fields in cases:
        source = out / f"{name}.input.json"
        source.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        before = source.read_bytes()
        arguments = [
            sys.executable,
            "-B",
            "-m",
            "openkb_eval.datasets.alignment_cli",
            command,
            "--input",
            str(source.resolve()),
        ]
        process = subprocess.run(
            arguments,
            cwd=repo,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        (out / f"{name}.stdout.json").write_text(process.stdout, encoding="utf-8")
        (out / f"{name}.stderr.log").write_text(process.stderr, encoding="utf-8")
        actual = json.loads(process.stdout)
        matches = []
        for path, expected in expected_fields.items():
            value: Any = actual
            for part in path.split("."):
                value = value[int(part)] if isinstance(value, list) else value[part]
            matches.append(
                {"field": path, "expected": expected, "actual": value, "passed": value == expected}
            )
        result = {
            "case": name,
            "command": arguments,
            "expected_exit": expected_exit,
            "actual_exit": process.returncode,
            "input_preserved": before == source.read_bytes(),
            "checks": matches,
        }
        result["passed"] = (
            process.returncode == expected_exit
            and result["input_preserved"]
            and all(check["passed"] for check in matches)
        )
        results.append(result)
    report = {
        "mode": "mock",
        "cases": len(results),
        "passed": sum(bool(item["passed"]) for item in results),
        "results": results,
        "formal_units_added": 0,
    }
    (out / "result.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        report = run_examples(args.out)
    except (OSError, ValueError, KeyError, IndexError) as error:
        print(json.dumps({"status": "input_error", "error": str(error)}, ensure_ascii=False))
        return 3
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "results"},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if report["passed"] == report["cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
