"""Compare full candidate vs frozen-baseline pytest logs node-by-node."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(r"D:\学习\KEYAN\openkb-eval_src\B侧P0-5至P0-8连续实施_DeepSeek_20261221_2016")
TESTS = ROOT / "03_验证记录" / "tests"


def analyse(path: Path) -> dict:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    nodes: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^(FAILED|ERROR)\s+([^\s]+)", line.strip())
        if m and "::" in m.group(2) or (m and m.group(2).startswith("tests/")):
            nodes[m.group(2)] = m.group(1)
    summary = ""
    counts = {}
    for line in reversed(text.splitlines()):
        m = re.search(r"(\d+) failed, (\d+) passed, (\d+) skipped.*?(\d+) errors", line)
        if m:
            summary = line.strip()
            counts = {"failed": int(m.group(1)), "passed": int(m.group(2)),
                      "skipped": int(m.group(3)), "errors": int(m.group(4))}
            break
    collection = sorted(set(re.findall(r"^ERROR (tests/[^\s]+)", text, flags=re.M)))
    return {"path": str(path), "counts": counts, "summary": summary,
            "non_green_nodes": nodes, "collection_error_files": collection}


def main() -> int:
    cand = analyse(TESTS / "full_candidate.log")
    base = analyse(TESTS / "full_baseline_c955105.log")
    c_nodes, b_nodes = set(cand["non_green_nodes"]), set(base["non_green_nodes"])
    diff = {
        "candidate": cand["counts"], "candidate_summary": cand["summary"],
        "baseline": base["counts"], "baseline_summary": base["summary"],
        "candidate_non_green": len(c_nodes), "baseline_non_green": len(b_nodes),
        "candidate_only_failures": sorted(c_nodes - b_nodes),
        "baseline_only_failures": sorted(b_nodes - c_nodes),
        "identical_non_green_set": c_nodes == b_nodes,
        "collection_error_files": cand["collection_error_files"],
        "collection_error_files_same_as_baseline": cand["collection_error_files"] == base["collection_error_files"],
        "note": "Both runs use the same command/flags (--continue-on-collection-errors) and the same 3 pre-existing collection-error modules; node-level non-green set must be identical.",
    }
    out = TESTS / "node_diff.json"
    out.write_text(json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: diff[k] for k in ("candidate", "baseline", "candidate_non_green",
                                           "baseline_non_green", "identical_non_green_set",
                                           "collection_error_files", "candidate_only_failures")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
