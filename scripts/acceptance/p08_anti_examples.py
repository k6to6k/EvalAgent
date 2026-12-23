"""Anti-example suite: mutate fresh copies of a real evidence bundle and verify rejection.

Each mutation gets a brand-new copy.  Expected failures are checked by business
reason substring, not by a hardcoded PASS flag.  The historical Wiki bundle is
structurally sound but its QA gold identifiers do not match the Wiki doc IDs;
the auditor reports that explicitly (formal benefit invalid), so this sample is
never treated as a valid gain/recovery measurement.

Historical reproduction only: this suite runs against the old P0-1..P0-4
evidence bundle and the historical FastGPT 751-row QA batch, neither of which
is an input to the current candidate.  They must be supplied explicitly:
  --old-root   / OPENKB_P08_OLD_ROOT      old P0-1..P0-4 handoff root (or its 06_e2e bundle)
  --fastgpt-qa / OPENKB_P08_FASTGPT_QA    historical FastGPT QA JSONL for wrong_qa_batch
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from evidence_audit import audit_governance_bundle, audit_retest_store  # noqa: E402
from p08_scenario_lib import BEFORE  # noqa: E402

SOURCE_RUN = "RUN-20261221-0001"
BUNDLE_FILES = (
    "evidence/formal_acceptance.sqlite",
    "evidence/operations_ledger.sqlite3",
    "evidence/retest_ledger.sqlite3",
    "evidence/wiki_retrieval_config.restored.json",
    "evidence/retest_request/report_store.db",
    "assets/QA-D3.expanded220.cases.jsonl",
)


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def _resolve_bundle(old_root: Path) -> Path:
    """Accept the old handoff root (containing 06_e2e/) or the 06_e2e bundle."""
    for candidate in (old_root / "06_e2e", old_root):
        if (candidate / "evidence").is_dir() and (candidate / "assets").is_dir():
            return candidate
    raise FileNotFoundError(
        f"historical old bundle not found under {old_root} "
        "(expected evidence/ and assets/ directly or under 06_e2e/; "
        "set --old-root or OPENKB_P08_OLD_ROOT)"
    )


def _copy_bundle(dst: Path, old: Path) -> Path:
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    for name in ("formal_acceptance.sqlite", "operations_ledger.sqlite3",
                 "retest_ledger.sqlite3", "wiki_retrieval_config.restored.json"):
        shutil.copy2(old / "evidence" / name, dst / name)
    shutil.copytree(old / "evidence" / "retest_request", dst / "retest_request")
    shutil.copy2(old / "assets" / "QA-D3.expanded220.cases.jsonl", dst / "QA.jsonl")
    return dst


def _audit(dst: Path, *, qa: Path | None = None, restored: Path | None = None,
           expected_run: str | None = SOURCE_RUN) -> dict:
    return audit_governance_bundle(
        management_db=dst / "formal_acceptance.sqlite",
        operations_ledger=dst / "operations_ledger.sqlite3",
        retest_ledger=dst / "retest_ledger.sqlite3",
        retest_store=dst / "retest_request" / "report_store.db",
        qa_path=qa or (dst / "QA.jsonl"),
        expected_source_run_id=expected_run,
        restored_target=restored or (dst / "wiki_retrieval_config.restored.json"),
    )


def _mutate_db(path: Path, sql: str, params: tuple = ()) -> int:
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _expect_rejected(name: str, run, *, expected_substrings: list[str]) -> dict:
    try:
        result = run()
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "failures": [f"EXCEPTION {type(exc).__name__}: {exc}"], "warnings": []}
    text = " | ".join(result.get("failures", []))
    matched = [needle for needle in expected_substrings if needle in text]
    return {
        "name": name, "rejected": (not result.get("ok", False)) and bool(matched),
        "expected": expected_substrings, "matched": matched,
        "failures": result.get("failures", [])[:12],
        "warnings": result.get("warnings", [])[:4],
        "formal_benefit_valid": result.get("formal_benefit_valid"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Historical anti-example suite over copies of the old P0-1..P0-4 evidence bundle.",
    )
    parser.add_argument("--work", required=True, type=Path,
                        help="temporary working dir for fresh copies (outside the handoff package)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--old-root", type=Path,
                        help="historical P0-1..P0-4 handoff root, or its 06_e2e bundle "
                             "(default: $OPENKB_P08_OLD_ROOT)")
    parser.add_argument("--fastgpt-qa", type=Path,
                        help="historical FastGPT 751-row QA JSONL for wrong_qa_batch "
                             "(default: $OPENKB_P08_FASTGPT_QA)")
    args = parser.parse_args(argv)
    old_root = args.old_root or _env_path("OPENKB_P08_OLD_ROOT")
    fastgpt_qa = args.fastgpt_qa or _env_path("OPENKB_P08_FASTGPT_QA")
    problems = []
    if old_root is None:
        problems.append("missing --old-root / OPENKB_P08_OLD_ROOT (historical P0-1..P0-4 package)")
    if fastgpt_qa is None:
        problems.append("missing --fastgpt-qa / OPENKB_P08_FASTGPT_QA (historical FastGPT 751-row QA JSONL)")
    if problems:
        print("error: " + "; ".join(problems), file=sys.stderr)
        return 2
    try:
        old = _resolve_bundle(old_root)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    missing = [str(path) for path in
               [old / name for name in BUNDLE_FILES] + [fastgpt_qa] if not path.is_file()]
    if missing:
        print("error: historical old bundle or FastGPT QA is incomplete; missing:\n  "
              + "\n  ".join(missing), file=sys.stderr)
        return 2
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    # Positive control: original copy is structurally sound; benefit is invalid
    # only because the sample's QA identifiers do not intersect the Wiki corpus.
    base = _copy_bundle(work / "baseline", old)
    positive = _audit(base)
    results.append({
        "name": "positive_structural_truth", "rejected": False,
        "ok": positive["ok"], "failures": positive["failures"][:8],
        "warnings": positive["warnings"][:4],
        "formal_benefit_valid": positive["formal_benefit_valid"],
        "expected_effect": "structural audit passes; formal benefit invalid due to CORPUS_MISMATCH",
    })

    def case(name: str, mutate, expected: list[str]) -> None:
        dst = _copy_bundle(work / name, old)
        mutate(dst)
        results.append(_expect_rejected(name, lambda: _audit(dst), expected_substrings=expected))

    def del_one(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        conn = sqlite3.connect(store)
        eid = conn.execute("select evidence_id from eval_evidence order by rowid limit 1").fetchone()[0]
        conn.execute("delete from eval_evidence where evidence_id=?", (eid,))
        conn.commit()
        conn.close()

    def del_all(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        conn = sqlite3.connect(store)
        conn.execute("delete from eval_evidence")
        conn.commit()
        conn.close()

    def replace_row(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        conn = sqlite3.connect(store)
        rows = conn.execute("select rowid,evidence_id,payload from eval_evidence order by rowid limit 2").fetchall()
        conn.execute("update eval_evidence set payload=? where rowid=?", (rows[1][2], rows[0][0]))
        conn.commit()
        conn.close()

    def extra_dup(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        conn = sqlite3.connect(store)
        row = conn.execute("select payload from eval_evidence order by rowid limit 1").fetchone()
        payload = json.loads(row[0])
        payload["evidence_id"] = "duplicated-row-id-0000000000000000"
        conn.execute("insert into eval_evidence(evidence_id,payload) values(?,?)",
                     ("duplicated-row-id-0000000000000000", json.dumps(payload, ensure_ascii=False)))
        conn.commit()
        conn.close()

    def wrong_run(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        _mutate_db(store, "update eval_batch_runs set run_id='RUN-OTHER-0001'")

    def wrong_batch_payload(d: Path) -> None:
        store = d / "retest_request" / "report_store.db"
        conn = sqlite3.connect(store)
        payload = json.loads(conn.execute("select payload from eval_batches").fetchone()[0])
        payload["batch_id"] = "wrong-batch-id"
        conn.execute("update eval_batches set payload=?", (json.dumps(payload, ensure_ascii=False),))
        conn.commit()
        conn.close()

    def single_sign(d: Path) -> None:
        mgmt = d / "formal_acceptance.sqlite"
        _mutate_db(mgmt, "delete from change_approval where id = (select max(id) from change_approval)")
        _mutate_db(mgmt, "update change_request set current_approvals=1")
        # Also remove the corresponding approval event, mimicking a single-signature write.
        _mutate_db(mgmt, "delete from proposal_lifecycle_event where id = (select max(id) from proposal_lifecycle_event where event_type='APPROVAL')")

    def dup_apply(d: Path) -> None:
        ledger = d / "operations_ledger.sqlite3"
        conn = sqlite3.connect(ledger)
        row = conn.execute("select * from operation where kind='apply'").fetchone()
        cols = [r[1] for r in conn.execute("pragma table_info(operation)")]
        values = list(row)
        # Same physical write retried under a second request identity.
        values[cols.index("request")] = "auto-apply:duplicate-request"
        conn.execute(
            f"insert into operation({','.join(cols)}) values({','.join('?'*len(cols))})", values,
        )
        conn.commit()
        conn.close()

    def fake_archive(d: Path) -> None:
        mgmt = d / "formal_acceptance.sqlite"
        _mutate_db(mgmt, "update rollback_recovery_archive set task_id='RETEST-NOT-EXIST', batch_json=replace(batch_json,'022bea5e2a9846ab8c767ffec4335917','ffffffffffffffffffffffffffffffff')")

    def missing_log(d: Path) -> None:
        mgmt = d / "formal_acceptance.sqlite"
        _mutate_db(mgmt, "delete from run_log where run_id in (select id from run where run_code=?)", (SOURCE_RUN,))

    def failed_but_archived(d: Path) -> None:
        ledger = d / "retest_ledger.sqlite3"
        _mutate_db(ledger, "update retest_requests set status='failed', error='runner timeout'")

    def target_not_restored(d: Path) -> None:
        (d / "wiki_retrieval_config.restored.json").write_text(
            json.dumps({**BEFORE, "judge_version": "v9"}), encoding="utf-8",
        )

    def wrong_qa(d: Path) -> None:
        # A different QA batch (FastGPT 751-row CRLF) is not the 220-case retest cohort.
        shutil.copy2(fastgpt_qa, d / "QA.jsonl")

    case("delete_one_evidence", del_one, ["EVIDENCE_MISSING_ROW", "EVIDENCE_COUNT_MISMATCH"])
    case("delete_all_evidence", del_all, ["EVIDENCE_MISSING_ROW", "EVIDENCE_COUNT_MISMATCH"])
    case("replace_one_evidence_payload", replace_row, ["EVIDENCE_PAYLOAD_REPLACED"])
    case("extra_duplicate_evidence_row", extra_dup, ["EVIDENCE_EXTRA_ROWS", "EVIDENCE_COUNT_MISMATCH"])
    case("wrong_run_mapping", wrong_run, ["WRONG_RUN"])
    case("wrong_batch_id", wrong_batch_payload, ["BATCH_ID_MISMATCH"])
    case("single_signature_write", single_sign, ["APPROVAL_COUNT_MISMATCH", "APPROVAL_IDENTITY_REUSED_OR_INSUFFICIENT", "APPROVAL_EVENT_MISMATCH"])
    case("duplicate_physical_apply", dup_apply, ["DUPLICATE_PHYSICAL_APPLY"])
    case("fake_archive_reference", fake_archive, ["ARCHIVE_TASK_MISMATCH", "ARCHIVE_STORE_BATCH_MISMATCH"])
    case("missing_run_log", missing_log, ["RUN_LOG_MISSING"])
    case("failed_retest_but_archived", failed_but_archived, ["RETEST_LEDGER_NOT_COMPLETED"])
    case("restored_target_not_baseline", target_not_restored, ["RESTORED_TARGET_DIGEST_MISMATCH"])
    case("wrong_qa_batch", wrong_qa, ["CASE_SET_MISMATCH", "SCORING_CASE_SET_MISMATCH"])

    summary = {
        "positive_structural": positive["ok"],
        "positive_formal_benefit_valid": positive["formal_benefit_valid"],
        "positive_warnings": positive["warnings"][:2],
        "cases": results,
        "all_negative_rejected": all(item.get("rejected") for item in results if item["name"] != "positive_structural_truth"),
        "negative_count": sum(1 for item in results if item["name"] != "positive_structural_truth"),
        "negative_rejected": sum(1 for item in results if item["name"] != "positive_structural_truth" and item.get("rejected")),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    for item in results:
        print(("POS " if item["name"] == "positive_structural_truth" else
               ("REJECTED " if item.get("rejected") else "MISSED ")) + item["name"],
              "" if item.get("rejected") or item["name"] == "positive_structural_truth"
              else str(item.get("failures")[:2]))
    print(json.dumps({k: summary[k] for k in ("positive_structural", "positive_formal_benefit_valid",
                                              "all_negative_rejected", "negative_rejected", "negative_count")},
                     ensure_ascii=False))
    ok = bool(summary["positive_structural"]) and not summary["positive_formal_benefit_valid"] and summary["all_negative_rejected"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
