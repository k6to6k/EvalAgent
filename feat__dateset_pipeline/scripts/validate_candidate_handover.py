"""校验 QA/SEC-D4 候选交接草案；只读文件，不写数据库。

用法：
  python scripts/validate_candidate_handover.py <候选.jsonl> --dataset QA --expected 157
  python scripts/validate_candidate_handover.py <候选.jsonl> --dataset SEC-D4 --expected 100
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

QA_DATASETS = {"QA-D1", "QA-D2", "QA-D3", "QA-D4", "QA-D4C", "QA-D5", "QA-D6", "QA-D7"}
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def canonical_sha256(value: dict) -> str:
    payload = {key: item for key, item in value.items() if key not in {"content_sha256", "_template", "note"}}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def validate(path: Path, dataset: str, expected: int) -> dict:
    rows = []
    errors = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            errors.append(f"第 {number} 行不是有效 JSON：{exc}")
            continue
        if not isinstance(row, dict):
            errors.append(f"第 {number} 行不是 JSON 对象")
            continue
        if row.get("_template") is True:
            errors.append(f"第 {number} 行仍为交接模板，不能入库")
            continue
        rows.append(row)
        for field in ("case_id", "dataset_id", "version", "batch_id", "status", "content_sha256"):
            value = row.get(field)
            if not isinstance(value, str) or not value or value.startswith(("REQUIRED_", "PENDING_", "COMPUTED_")):
                errors.append(f"第 {number} 行 {field} 未提供真实值")
        if row.get("status") != "pending":
            errors.append(f"第 {number} 行候选状态必须为 pending")
        digest = row.get("content_sha256")
        if isinstance(digest, str) and SHA256_RE.fullmatch(digest) and digest != canonical_sha256(row):
            errors.append(f"第 {number} 行 content_sha256 与规范化内容不一致")
        if dataset == "QA" and row.get("dataset_id") not in QA_DATASETS:
            errors.append(f"第 {number} 行 dataset_id 不属于 QA 规范目录")
        if dataset == "SEC-D4":
            if row.get("dataset_id") != "SEC-D4":
                errors.append(f"第 {number} 行不是 SEC-D4")
            if row.get("unit_type") not in {"pair", "probe"}:
                errors.append(f"第 {number} 行须明确 pair/probe 统计单位")
            if row.get("unit_type") == "pair" and not row.get("pair_id"):
                errors.append(f"第 {number} 行缺 pair_id")
            if row.get("unit_type") == "probe" and not row.get("probe_id"):
                errors.append(f"第 {number} 行缺 probe_id")
    if len(rows) != expected:
        errors.append(f"实际 {len(rows)} 条，预期 {expected} 条")
    identifiers = [str(row.get("case_id")) for row in rows]
    duplicates = sorted(key for key, value in Counter(identifiers).items() if value > 1)
    if duplicates:
        errors.append(f"case_id 重复：{duplicates}")
    return {
        "valid": not errors,
        "file": str(path),
        "dataset": dataset,
        "count": len(rows),
        "expected": expected,
        "per_dataset": dict(sorted(Counter(str(row.get("dataset_id")) for row in rows).items())),
        "errors": errors,
        "s5_delivered": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--dataset", choices=("QA", "SEC-D4"), required=True)
    parser.add_argument("--expected", type=int, required=True)
    args = parser.parse_args()
    result = validate(args.path, args.dataset, args.expected)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
