"""Read-only linkage and schema preview for native S2 QA-D1 handover files.

Original case IDs and batch fields are retained. The projection adds only the
field aliases needed by the existing schema preview and is written to a new
output directory. Exit codes follow schema-recheck: 0 passed, 1 failed,
2 incomplete, 3 input error. This command never creates a release or ledger.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.datasets import schema_recheck as sr  # noqa: E402


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inspect_materials(
    handover: Path, s3_report: Path, s1_report: Path, output: Path
) -> dict[str, Any]:
    report = read_json(s3_report)
    s1 = read_json(s1_report)
    facts = read_json(handover / "verification_facts.json")
    if not isinstance(report, dict) or not isinstance(s1, dict) or not isinstance(facts, dict):
        raise ValueError("S1、S3 与 verification_facts 必须是 JSON 对象")
    expected = report.get("input_sha256")
    if not isinstance(expected, dict):
        raise ValueError("S3 报告缺少 input_sha256")
    output.mkdir(parents=True, exist_ok=False)
    links = []
    for name, digest in expected.items():
        if not isinstance(name, str) or Path(name).name != name or name in (".", ".."):
            raise ValueError(f"input_sha256 路径不合规：{name!r}")
        path = handover / name
        actual = sha256(path) if path.is_file() else None
        links.append(
            {
                "file": name,
                "expected_sha256": digest,
                "actual_sha256": actual,
                "status": "passed" if actual == digest else "failed",
            }
        )
    required = {"candidates.jsonl", "corpus.jsonl", "verification_facts.json"}
    for missing in sorted(required - set(expected)):
        links.append({"file": missing, "status": "missing", "detail": "S3 未登记该输入指纹"})
    rows = [
        json.loads(line)
        for line in (handover / "candidates.jsonl").read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]
    projected = []
    case_ids = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not isinstance(row.get("case"), dict):
            raise ValueError(f"第 {index} 条候选缺少 case 对象")
        native = row["case"]
        case_id = native.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            raise ValueError(f"第 {index} 条候选缺少 case_id")
        case_ids.append(case_id)
        projected.append(
            {
                "case": {
                    "case_id": case_id,
                    "dataset_id": native.get("dataset_id"),
                    "case": native.get("question"),
                    "gold": facts.get(case_id),
                    "gold_doc_ids": native.get("gold_doc_ids"),
                    "difficulty": native.get("difficulty"),
                    "relevance_grades": native.get("relevance_grades"),
                },
                "trace": row.get("trace", {}),
            }
        )
    projection = output / "schema_preview.jsonl"
    projection.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in projected), encoding="utf-8"
    )
    batch_id = s1.get("batch_id")
    if not isinstance(batch_id, str) or sr.BATCH_ID_RE.fullmatch(batch_id) is None:
        raise ValueError("S1 报告缺少规范 batch_id")
    preview = sr.recheck_units(projection, dataset="QA-D1", batch_id=batch_id).as_dict()
    source_batch = report.get("source_batch_id", report.get("batch_id"))
    identity_ok = len(set(case_ids)) == len(case_ids) and set(case_ids) == set(facts)
    status = preview["status"]
    if (
        not identity_ok
        or source_batch != batch_id
        or any(item["status"] == "failed" for item in links)
    ):
        status = "failed"
    elif any(item["status"] == "missing" for item in links) and status == "passed":
        status = "missing"
    result = {
        "status": status,
        "case_ids": case_ids,
        "unique_candidates": len(set(case_ids)),
        "candidate_and_facts_ids_match": identity_ok,
        "s1_batch_id": batch_id,
        "s3_source_batch_id": source_batch,
        "batch_ids_match": source_batch == batch_id,
        "inputs": links,
        "schema_preview": preview,
        "projection": {
            "path": str(projection),
            "case_id_preserved": True,
            "unit_id_mapping": "unimplemented",
            "aliases": {"case.question": "case.case", "verification_facts[case_id]": "case.gold"},
        },
        "s3": {
            key: report.get(key)
            for key in ("accepted", "diagnostic_only", "pass_rate", "diagnostic_pass_rate")
        },
        "release_authorized": False,
        "formal_units_added": 0,
        "source_files": {
            "s1_report": {"path": str(s1_report), "sha256": sha256(s1_report)},
            "s3_report": {"path": str(s3_report), "sha256": sha256(s3_report)},
        },
    }
    (output / "material_check.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handover", type=Path, required=True)
    parser.add_argument("--s3-report", type=Path, required=True)
    parser.add_argument("--s1-report", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = inspect_materials(args.handover, args.s3_report, args.s1_report, args.out)
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        print(json.dumps({"status": "input_error", "error": str(error)}, ensure_ascii=False))
        return 3
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "missing": 2, "unimplemented": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
