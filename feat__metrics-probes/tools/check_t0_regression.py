"""Run the synthetic T0 regression check through the public CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any


EXPECTED_RESULTS = {
    "recall_in_domain:QA-D1",
    "recall_cross_domain:QA-D2",
    "recall_multi_hop:QA-D3",
    "ndcg:QA-D1",
    "ndcg:QA-D2",
    "ndcg:QA-D3",
}


def check_baseline(report: dict[str, Any]) -> list[str]:
    if report["status"] != "completed":
        return ["T0 batch did not complete"]

    rows = report["results"]
    identifiers = {row["metric_run_id"] for row in rows}
    if identifiers != EXPECTED_RESULTS or len(rows) != len(EXPECTED_RESULTS):
        return ["T0 results do not match the six expected metric runs"]

    problems = []
    for row in rows:
        identifier = row["metric_run_id"]
        value = row["value"]
        if not row["coverage"]["complete"] or row["sample"]["valid_count"] != 1:
            problems.append(f"{identifier}: expected one valid case and complete coverage")
        elif type(value) not in (int, float) or value != 1.0:
            problems.append(f"{identifier}: expected 1.0, got {value!r}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("runs/ci/t0-regression.json"))
    output = parser.parse_args().output
    output.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory() as workdir, output.open("w", encoding="utf-8") as report:
        completed = subprocess.run(
            [
                sys.executable, "-X", "utf8", "-m", "openkb_eval.cli.main", "run",
                "--adapter=mock", "--datasets=QA-D1,QA-D2,QA-D3",
                "--metrics=recall_in_domain,recall_cross_domain,recall_multi_hop,ndcg",
                "--level=t0", "--format=json", "--store", str(Path(workdir) / "results.sqlite3"),
            ],
            stdout=report,
            check=False,
        )
    if completed.returncode:
        print(f"T0 CLI exited with {completed.returncode}. Report path: {output}", file=sys.stderr)
        return completed.returncode if completed.returncode in (1, 2, 3) else 1

    try:
        problems = check_baseline(json.loads(output.read_text(encoding="utf-8")))
    except (ValueError, TypeError, KeyError):
        problems = ["T0 CLI report does not have the expected JSON structure"]
    for problem in problems:
        print(problem, file=sys.stderr)
    print(f"Synthetic T0 regression {'failed' if problems else 'passed'}. Report path: {output}")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
