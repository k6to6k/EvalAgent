"""T1: read-only real report-batch -> Perception lineage probe.

Uses the real tool report_store.db + shared_v13.sqlite3, current rules and the
FastGPT retest config.  Never writes either database, never creates an
Incident, never calls Probe/LLM or writes the target.  The output is a JSON
evidence bundle for A-side consumption and audit.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.evolve.measurement_lineage import probe_measurements  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only real measurement -> Perception lineage probe")
    ap.add_argument("--report-store", required=True)
    ap.add_argument("--shared-db", required=True)
    ap.add_argument("--rules", default=str(ROOT / "data" / "fastgpt_e2e" / "fastgpt_recall_rules.yaml"))
    ap.add_argument("--retest-config", default=str(ROOT / "config" / "retest.json"))
    ap.add_argument("--qa-path", default=None)
    ap.add_argument("--batch-ids", nargs="*", default=None)
    ap.add_argument("--include-phases", action="store_true", help="also audit the four FastGPT growth phases")
    ap.add_argument("--out", required=True)
    ap.add_argument("--base-dir", default=str(ROOT))
    ap.add_argument("--fail-on-mismatch", action="store_true",
                    help="return non-zero when any lineage check reports a real mismatch")
    args = ap.parse_args(argv)
    result = probe_measurements(
        report_store=args.report_store,
        shared_db=args.shared_db,
        rules_path=args.rules,
        retest_config=args.retest_config,
        base_dir=args.base_dir,
        qa_path=args.qa_path,
        batch_ids=args.batch_ids or None,
        include_phases=args.include_phases,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = result.get("summary") or {}
    print(json.dumps({
        "schema": result.get("schema"),
        "out": str(out.resolve()),
        "batch_count": summary.get("batch_count"),
        "formal_incident_eligible_batches": summary.get("formal_incident_eligible_batches"),
        "preview_rule_matched_batches": summary.get("preview_rule_matched_batches"),
        "incident_persisted_count": summary.get("incident_persisted_count"),
        "all_checks_ok": summary.get("all_checks_ok"),
        "findings": summary.get("findings"),
    }, ensure_ascii=False, indent=2))
    # A read-only evidence probe can succeed while still recording real
    # findings (e.g. target identity unknown / corpus snapshot not frozen).
    # Returning 2 by default would confuse "probe ran" with "harness error";
    # use --fail-on-mismatch for CI-style strictness.
    if args.fail_on_mismatch and not summary.get("all_checks_ok"):
        return 2
    return 0 if summary.get("batch_count") else 2


if __name__ == "__main__":
    raise SystemExit(main())
