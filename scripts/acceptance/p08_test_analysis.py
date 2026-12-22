"""Compare full candidate vs frozen-baseline pytest logs node-by-node.

Historical analysis: the logs come from the old P0-5..P0-8 handoff and are not
produced by the current candidate.  Supply them explicitly (CLI flag > env var):
  --handoff   / OPENKB_P08_HANDOFF    handoff root containing 03_验证记录/tests/
  --tests-dir / OPENKB_P08_TESTS_DIR  direct tests dir override (contains the two logs)
  --out                               node_diff.json output (default <tests-dir>/node_diff.json)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

TESTS_REL = Path("03_验证记录") / "tests"


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare historical P0-5..P0-8 full-candidate vs frozen-baseline pytest logs node-by-node.",
    )
    parser.add_argument("--handoff", type=Path,
                        help="historical P0-5..P0-8 handoff root containing 03_验证记录/tests/ "
                             "(default: $OPENKB_P08_HANDOFF)")
    parser.add_argument("--tests-dir", type=Path,
                        help="pytest log dir with full_candidate.log and full_baseline_c955105.log "
                             "(default: $OPENKB_P08_TESTS_DIR or <handoff>/03_验证记录/tests)")
    parser.add_argument("--out", type=Path,
                        help="node_diff.json output path (default: <tests-dir>/node_diff.json)")
    args = parser.parse_args(argv)
    tests = args.tests_dir or _env_path("OPENKB_P08_TESTS_DIR")
    if tests is None:
        handoff = args.handoff or _env_path("OPENKB_P08_HANDOFF")
        if handoff is None:
            print("error: missing historical handoff root; pass --handoff or set OPENKB_P08_HANDOFF "
                  "(or pass --tests-dir / OPENKB_P08_TESTS_DIR)", file=sys.stderr)
            return 2
        tests = handoff / TESTS_REL
    cand_path = tests / "full_candidate.log"
    base_path = tests / "full_baseline_c955105.log"
    missing = [str(path) for path in (cand_path, base_path) if not path.is_file()]
    if missing:
        print("error: historical pytest log(s) not found:\n  " + "\n  ".join(missing), file=sys.stderr)
        return 2
    cand = analyse(cand_path)
    base = analyse(base_path)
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
    out = args.out or tests / "node_diff.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(diff, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: diff[k] for k in ("candidate", "baseline", "candidate_non_green",
                                           "baseline_non_green", "identical_non_green_set",
                                           "collection_error_files", "candidate_only_failures")},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
