"""Historical reproduction: the old verifier's false-positive on an isolated copy of the old package.

1. copy the historical B handoff to a fresh isolated directory;
2. run its own verify_delivery --scope b (control, expected PASS);
3. delete all 221 eval_evidence rows from the retest report store;
4. recompute SHA256SUMS with the old verifier's own --write-manifest;
5. rerun the old verifier (expected: still PASS -> reproduced false positive);
6. run the new evidence audit on the same copy (expected: FAIL with missing rows).
The copy is removed afterwards; logs/hashes stay in the handoff.

Historical inputs have no portable default and are never the current candidate:
  --old-root / OPENKB_P08_OLD_ROOT   old P0-1..P0-4 handoff (verify_delivery.py + 06_e2e/)
  --python   / OPENKB_PYTHON         interpreter for the old verifier (default: sys.executable)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from evidence_audit import audit_retest_store  # noqa: E402


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def _resolve_handoff(root: Path) -> Path:
    """Accept the old handoff root, or its 06_e2e dir when verify_delivery.py sits above it."""
    if (root / "verify_delivery.py").is_file():
        return root
    if root.name == "06_e2e" and (root.parent / "verify_delivery.py").is_file():
        return root.parent
    return root


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 600) -> dict:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout)
    return {
        "cmd": cmd,
        "exit": proc.returncode,
        "stdout": proc.stdout.decode("utf-8", "replace"),
        "stderr": proc.stderr.decode("utf-8", "replace"),
    }


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Historical reproduction of the old verifier's false-positive on an isolated "
                    "copy of the old P0-1..P0-4 handoff package.",
    )
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--old-root", type=Path,
                        help="historical P0-1..P0-4 handoff root containing verify_delivery.py "
                             "and 06_e2e/ (default: $OPENKB_P08_OLD_ROOT)")
    parser.add_argument("--python",
                        help="Python interpreter for the old verifier "
                             "(default: $OPENKB_PYTHON or sys.executable)")
    args = parser.parse_args(argv)
    old_root = args.old_root or _env_path("OPENKB_P08_OLD_ROOT")
    if old_root is None:
        print("error: missing historical package root; pass --old-root or set OPENKB_P08_OLD_ROOT",
              file=sys.stderr)
        return 2
    old_handoff = _resolve_handoff(old_root)
    python = args.python or os.environ.get("OPENKB_PYTHON") or sys.executable
    old_verifier = old_handoff / "verify_delivery.py"
    store = old_handoff / "06_e2e/evidence/retest_request/report_store.db"
    qa = old_handoff / "06_e2e/assets/QA-D3.expanded220.cases.jsonl"
    missing = [str(path) for path in (old_verifier, store, qa) if not path.is_file()]
    if missing:
        print("error: historical old package is incomplete; missing:\n  " + "\n  ".join(missing)
              + "\n(pass --old-root or set OPENKB_P08_OLD_ROOT)", file=sys.stderr)
        return 2
    if not (Path(python).is_file() or shutil.which(python)):
        print(f"error: Python interpreter not found: {python} "
              "(set --python or OPENKB_PYTHON)", file=sys.stderr)
        return 2
    work = args.work.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    copy = work / "old_package_copy"
    print("copying old package ...", flush=True)
    shutil.copytree(old_handoff, copy)
    old_verifier = copy / "verify_delivery.py"
    store = copy / "06_e2e/evidence/retest_request/report_store.db"
    qa = copy / "06_e2e/assets/QA-D3.expanded220.cases.jsonl"

    before = _run([python, "-B", str(old_verifier), "--root", str(copy), "--scope", "b"], cwd=copy)
    (out / "old_verifier_before.log").write_text(before["stdout"] + "\n[stderr]\n" + before["stderr"], encoding="utf-8")

    conn = sqlite3.connect(store)
    before_count = conn.execute("SELECT COUNT(*) FROM eval_evidence").fetchone()[0]
    conn.execute("DELETE FROM eval_evidence")
    conn.commit()
    conn.close()
    after_count = sqlite3.connect(store).execute("SELECT COUNT(*) FROM eval_evidence").fetchone()[0]

    manifest = _run([python, "-B", str(old_verifier), "--root", str(copy), "--scope", "b", "--write-manifest"], cwd=copy)
    after = _run([python, "-B", str(old_verifier), "--root", str(copy), "--scope", "b"], cwd=copy)
    (out / "old_verifier_after_delete.log").write_text(after["stdout"] + "\n[stderr]\n" + after["stderr"], encoding="utf-8")

    new_audit = audit_retest_store(
        store, qa_path=qa, expected_run_id="RUN-20261221-0001",
    )
    new_audit["evidence_count_before"] = before_count
    new_audit["evidence_count_after"] = after_count
    new_audit["store_sha256"] = _sha(store)
    (out / "new_audit_after_delete.json").write_text(
        json.dumps(new_audit, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    summary = {
        "old_package": str(old_handoff),
        "old_verify_before_exit": before["exit"],
        "old_verify_after_delete_exit": after["exit"],
        "manifest_recompute_exit": manifest["exit"],
        "evidence_count_before": before_count,
        "evidence_count_after": after_count,
        "reproduced_false_positive": before["exit"] == 0 and after["exit"] == 0 and before_count > 0 and after_count == 0,
        "new_audit_ok": new_audit["ok"],
        "new_audit_failures": new_audit["failures"][:8],
        "new_audit_formal_benefit_valid": new_audit["formal_benefit_valid"],
        "new_audit_warnings": new_audit["warnings"][:3],
        "old_manifest_tail": manifest["stdout"][-400:],
    }
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # Remove the 197 MB copy; the logs + hashes + new-audit detail remain.
    shutil.rmtree(copy, ignore_errors=True)
    return 0 if summary["reproduced_false_positive"] and not summary["new_audit_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
