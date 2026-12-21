"""Reproduce the old verifier's false-positive on an isolated copy of the old package.

1. copy the historical B handoff to a fresh isolated directory;
2. run its own verify_delivery --scope b (control, expected PASS);
3. delete all 221 eval_evidence rows from the retest report store;
4. recompute SHA256SUMS with the old verifier's own --write-manifest;
5. rerun the old verifier (expected: still PASS -> reproduced false positive);
6. run the new evidence audit on the same copy (expected: FAIL with missing rows).
The copy is removed afterwards; logs/hashes stay in the handoff.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from evidence_audit import audit_retest_store  # noqa: E402

OLD_HANDOFF = Path(
    r"D:\学习\KEYAN\openkb-eval_src\B侧P0-1至P0-4连续实施_DeepSeek_20261221_1515"
)
PYTHON = r"D:\python\python.exe"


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
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    work = args.work.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    copy = work / "old_package_copy"
    print("copying old package ...", flush=True)
    shutil.copytree(OLD_HANDOFF, copy)
    old_verifier = copy / "verify_delivery.py"
    store = copy / "06_e2e/evidence/retest_request/report_store.db"
    qa = copy / "06_e2e/assets/QA-D3.expanded220.cases.jsonl"

    before = _run([PYTHON, "-B", str(old_verifier), "--root", str(copy), "--scope", "b"], cwd=copy)
    (out / "old_verifier_before.log").write_text(before["stdout"] + "\n[stderr]\n" + before["stderr"], encoding="utf-8")

    conn = sqlite3.connect(store)
    before_count = conn.execute("SELECT COUNT(*) FROM eval_evidence").fetchone()[0]
    conn.execute("DELETE FROM eval_evidence")
    conn.commit()
    conn.close()
    after_count = sqlite3.connect(store).execute("SELECT COUNT(*) FROM eval_evidence").fetchone()[0]

    manifest = _run([PYTHON, "-B", str(old_verifier), "--root", str(copy), "--scope", "b", "--write-manifest"], cwd=copy)
    after = _run([PYTHON, "-B", str(old_verifier), "--root", str(copy), "--scope", "b"], cwd=copy)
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
        "old_package": str(OLD_HANDOFF),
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
