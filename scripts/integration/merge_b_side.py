"""One-time B-S1 source bootstrap onto the A unified baseline.

Only sources selected by the independent audit are copied.  B import roots are
remapped to A's moved packages.  Divergent files requiring semantic merge
(router, management service/api, judge client, web page, merged tests) are
deliberately excluded and are edited/validated separately.

DO NOT rerun after the integrated branch has manual merges: this is the
original bootstrap record, not an idempotent patch tool.  Later alignment
(dynamic retest config, unified page, archive/closeout, provider_client,
candidate compatibility, release A-layout rewrite) is recorded in the final
commit and implementation report.  Rerunning would overwrite those edits.

Usage:
    python -B scripts/integration/merge_b_side.py --source D:/.../EvalAgent
Run from the integration worktree.  Does not write to the source tree.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

HERE = Path(__file__).resolve().parents[2]
SRC = HERE / "src" / "openkb_eval"

# B paths are relative to the B repository root.
OVERWRITE = [
    # B-only production modules selected by the audit (not candidate/release/judge consumer).
    "agent/src/openkb_eval/evolve/formal_assembly.py",
    "agent/src/openkb_eval/evolve/proposal_capability.py",
    "agent/src/openkb_eval/evolve/report_store_retest.py",
    "agent/src/openkb_eval/evolve/rollback_retest.py",
    "agent/src/openkb_eval/evolve/runtime_gate.py",
    "agent/src/openkb_eval/evolve/live_handoff.py",
    "agent/src/openkb_eval/evolve/shared_review.py",
    # B enhancements to modules which A left at ancestor semantics.
    "agent/src/openkb_eval/evolve/change_executor.py",
    "agent/src/openkb_eval/evolve/handoff_proposal_store.py",
    "agent/src/openkb_eval/evolve/handoff_simulation.py",
    "agent/src/openkb_eval/evolve/judge_calibration_executor.py",
    "agent/src/openkb_eval/evolve/management/changes.py",
    "agent/src/openkb_eval/evolve/metric_target_executor.py",
    "agent/src/openkb_eval/evolve/proposal_verification.py",
    "agent/src/openkb_eval/evolve/redteam_library_executor.py",
    "agent/src/openkb_eval/evolve/rules.py",
    "agent/src/openkb_eval/evolve/shared_input.py",
    "agent/src/openkb_eval/evolve/stages/perception.py",
    "agent/src/openkb_eval/evolve/tools/metric_http.py",
]

# B formal entry is migrated as a separate validated profile; serve_agent remains A UI.
ROOT_FILES = ["agent/formal_server.py"]
ROOT_FILES += ["agent/app.py"]

# Test support and B regression files that exercise retained behavior.
TEST_FILES = [
    "agent/tests/support/__init__.py",
    "agent/tests/support/fault_formal_runner.py",
    "agent/tests/support/hold_gate.py",
    "agent/tests/unit/evolve/test_dual_signature.py",
    "agent/tests/unit/evolve/test_persistence.py",
    "agent/tests/unit/evolve/test_preview.py",
    "agent/tests/unit/evolve/test_rollback_retest.py",
    "agent/tests/unit/evolve/test_runtime_boundary.py",
    "agent/tests/unit/evolve/test_sqlite_resource_ownership.py",
    "agent/tests/unit/evolve/test_w2_validation.py",
    "agent/tests/unit/test_handoff_simulation.py",
    "agent/tests/unit/test_p0_3_evidence_hardening.py",
    "agent/src/openkb_eval/evolve/candidate_acceptance.yaml",
]

REPLACEMENTS = [
    ("openkb_eval.core", "openkb_eval.agent_core"),
    ("openkb_eval.cli", "openkb_eval.agent_cli"),
]

# B version replaces A's older tests; keep A's retrieval tests intact and carry
# B's independent recovery/history assertions under a distinct filename.
RENAMED_TESTS = {
    "agent/tests/unit/evolve/test_change_executor.py":
        "tests/unit/evolve/test_b_change_executor_history.py",
}


def rewrite(text: str) -> str:
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    return text


def dest(rel: str) -> Path:
    # agent/src/openkb_eval/foo -> src/openkb_eval/foo
    if rel.startswith("agent/src/"):
        return HERE / "src" / rel[len("agent/src/"):]
    if rel.startswith("agent/tests/"):
        return HERE / "tests" / rel[len("agent/tests/"):]
    if rel == "agent/formal_server.py":
        return HERE / "formal_server.py"
    if rel == "agent/app.py":
        return HERE / "app.py"
    if rel.startswith("agent/release/"):
        return HERE / rel[len("agent/"):]
    return HERE / rel


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    source = args.source.resolve()
    if not (source / "agent" / "src" / "openkb_eval").is_dir():
        raise SystemExit(f"not a B source tree: {source}")
    copied = []
    for group in (OVERWRITE, ROOT_FILES, TEST_FILES):
        for rel in group:
            src = source / rel
            if not src.is_file():
                raise SystemExit(f"missing B input: {rel}")
            target = dest(rel)
            text = rewrite(src.read_text(encoding="utf-8"))
            if not args.dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8", newline="\n")
            copied.append(target.relative_to(HERE).as_posix())
    release_root = source / "agent" / "release"
    if release_root.is_dir():
        for src in sorted(p for p in release_root.rglob("*") if p.is_file()):
            if "__pycache__" in src.parts:
                continue
            rel = src.relative_to(source).as_posix()
            target = dest(rel)
            data = src.read_bytes()
            if src.suffix.lower() in {".py", ".ps1", ".md", ".txt"}:
                data = rewrite(data.decode("utf-8")).encode("utf-8")
            if src.suffix.lower() == ".ps1" and not data.startswith(b"\xef\xbb\xbf"):
                # Windows PowerShell 5.1 needs UTF-8 BOM to parse Chinese literals.
                data = b"\xef\xbb\xbf" + data
            if not args.dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            copied.append(target.relative_to(HERE).as_posix())
    for rel, target_rel in RENAMED_TESTS.items():
        src = source / rel
        target = HERE / target_rel
        if not args.dry_run:
            target.write_text(rewrite(src.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
        copied.append(target_rel)
    print(f"selected B sources: {len(copied)} (dry_run={args.dry_run})")
    for item in copied:
        print("  " + item)


if __name__ == "__main__":
    main()
