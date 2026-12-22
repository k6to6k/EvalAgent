"""Independent rejudge for the migrated 18 scenarios.

Read-only: derives every verdict from persisted raw HTTP results and SQLite/
journal/target snapshots produced by ``p08_18_scenarios.py``.  It does not
import the scenario driver and does not trust pre-computed pass flags.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

OLD_CASES = [
    "legacy", "parallel", "concurrent", "pre-drift", "damaged", "nonapprover",
    "no-snapshot", "bad-snapshot", "rollback-drift",
    "B-damage", "D-drift", "A", "B", "C", "D", "R1-damage", "R2-damage", "R3-damage",
]


def _load(case_dir: Path, label: str) -> dict:
    snap = case_dir / "snapshots" / label
    db = snap / "handoff.sqlite"
    result: dict = {"label": label}
    if not db.is_file():
        return result
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "select status,current_approvals,required_approvals,rollback_status from change_request"
        ).fetchone()
        result.update({
            "status": row[0], "signatures": row[1], "required": row[2], "rollback": row[3],
            "events": dict(conn.execute(
                "select event_type,count(*) from proposal_lifecycle_event group by event_type"
            )),
            "evidence_codes": sorted(row[0] for row in conn.execute("select evidence_code from evidence")),
            "approvals": conn.execute("select count(*) from change_approval").fetchone()[0],
        })
        audit = conn.execute(
            "select 1 from sqlite_master where name='handoff_recovery_audit'"
        ).fetchone()
        result["audit"] = conn.execute("select count(*) from handoff_recovery_audit").fetchone()[0] if audit else 0
    finally:
        conn.close()
    journal = snap / "calibration.json.operations.sqlite3"
    ops: list[list] = []
    if journal.is_file():
        conn = sqlite3.connect(journal)
        try:
            ops = [list(row) for row in conn.execute(
                "select kind,coalesce(json_extract(receipt,'$.status'),'no-receipt') from operation order by rowid"
            )]
        finally:
            conn.close()
    result["journal"] = ops
    writes = snap / "writes.txt"
    result["writes"] = writes.read_text(encoding="utf-8").splitlines() if writes.is_file() else []
    cal = snap / "calibration.json"
    if cal.is_file():
        result["file"] = json.loads(cal.read_text(encoding="utf-8")).get("judge_version")
    point = snap / "point"
    if point.is_file():
        result["point"] = point.read_text(encoding="utf-8").strip()
    return result


def _calls(raw: dict) -> dict[str, list]:
    return {item["tag"]: item["result"] for item in raw.get("calls", [])}


def _audit_ok(before: dict, after: dict) -> bool:
    return int(after.get("audit", 0)) >= int(before.get("audit", 0))


def judge_case(case: str, case_dir: Path) -> tuple[bool, list[str], dict]:
    reasons: list[str] = []
    raw = json.loads((case_dir / "raw.json").read_text(encoding="utf-8"))
    calls = _calls(raw)
    snaps = {label: _load(case_dir, label) for label in (
        "pre", "restart", "first", "pre_restore", "cold", "post", "final"
    ) if (case_dir / "snapshots" / label).is_dir()}
    details: dict = {"raw_calls": {k: v for k, v in calls.items()}, "phases": {}}
    for label, snap in snaps.items():
        details["phases"][label] = {
            key: snap.get(key) for key in
            ("status", "signatures", "rollback", "events", "audit", "journal", "writes", "file", "point")
        }

    def check(cond: bool, message: str) -> None:
        if not cond:
            reasons.append(message)

    def eq(label: str, key: str, expected) -> None:
        value = snaps.get(label, {}).get(key)
        check(value == expected, f"{label}.{key}={value!r}, expected {expected!r}")

    def state_is(label: str, *, status=None, signatures=None, rollback=None, writes=None,
                 journal=None, file=None) -> None:
        for key, expected in (
            ("status", status), ("signatures", signatures), ("rollback", rollback),
            ("writes", writes), ("journal", journal), ("file", file),
        ):
            if expected is not None:
                eq(label, key, expected)

    if case == "legacy":
        check(calls.get("first") == [200, "partially_approved"], "first sign should be 1/2")
        check(calls.get("restart_query") == [200, "partially_approved"], "restart keeps 1/2")
        check(calls.get("second") == [200, "APPLIED"], "second sign should apply")
        check(calls.get("final_query") == [200, "APPLIED"], "final read APPLIED")
        check(calls.get("repeat") == [200, "APPLIED"], "repeat after APPLIED is idempotent")
        state_is("pre", status="partially_approved", signatures=1, writes=[], journal=[], file="v1")
        check(snaps["restart"]["writes"] == [] and snaps["restart"]["journal"] == [], "restart at 1/2 must not write")
        check(snaps["restart"]["events"] == {"APPROVAL": 1}, "restart must not add approval")
        state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2}, "post event counts")
        state_is("final", status="APPLIED", signatures=2, writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(len(raw.get("calls", [])) == 5, "legacy should execute 5 requests")
    elif case == "parallel":
        check(raw.get("first") == [200, "partially_approved"], "first sign")
        check(raw.get("responses") == [[200, "APPLIED"]] * 5, "five parallel second signs all APPLIED")
        state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2}, "single approval pair")
    elif case == "concurrent":
        check(raw.get("timed") == [0, "TimeoutError"], "first delayed response must time out")
        repeats = [item["result"] for item in raw.get("calls", []) if item["tag"].startswith("repeat")]
        check(repeats == [[200, "APPLIED"]] * 5, "five concurrent repeats all APPLIED")
        state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2}, "one approval pair")
    elif case == "pre-drift":
        check(calls.get("second_drift") == [409, 3001], "drifted second sign must be blocked")
        check(calls.get("retry") == [200, "APPLIED"], "restored target retry applies")
        state_is("pre_restore", status="partially_approved", signatures=1, writes=[], journal=[], file="v9")
        check(snaps["pre_restore"]["audit"] >= 1, "drift block recorded an audit issue")
        state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(snaps["post"]["audit"] >= 1, "audit retained after retry")
    elif case == "damaged":
        check(calls.get("revoke_first") == [200, "SUCCEEDED"], "Ops1 revoke succeeds")
        check(calls.get("revoke_repeat") == [200, "SUCCEEDED"], "repeat revoke idempotent")
        state_is("first", status="APPLIED", rollback="ROLLED_BACK", writes=["v2", "v1"],
                 journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]], file="v1")
        state_is("post", status="APPLIED", rollback="ROLLED_BACK", writes=["v2", "v1"],
                 journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]], file="v1")
        check(raw.get("damage_rows") == 1, "evidence damage applied")
        check("W5-r1-EV-01" not in snaps["post"]["evidence_codes"], "evidence code was actually damaged")
        check(snaps["post"]["audit"] >= snaps["first"]["audit"] >= 2, "recovery issue audit recorded")
    elif case == "nonapprover":
        check(calls.get("revoke_first") == [403, 1004], "viewer revoke denied 403/1004")
        check(calls.get("revoke_repeat") == [200, "SUCCEEDED"], "authorized revoke succeeds")
        state_is("first", status="APPLIED", rollback="NOT_REQUIRED", writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        state_is("post", status="APPLIED", rollback="ROLLED_BACK", writes=["v2", "v1"],
                 journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]], file="v1")
        check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2, "ROLLBACK": 2}, "rollback event pair")
    elif case == "no-snapshot":
        check(calls.get("revoke_first") == [409, 3001], "missing journal blocks rollback")
        check(calls.get("revoke_repeat") == [409, 3001], "repeat still blocked")
        state_is("first", status="APPLIED", rollback="PENDING", writes=["v2"], journal=[], file="v2")
        state_is("post", status="APPLIED", rollback="PENDING", writes=["v2"], journal=[], file="v2")
        check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2, "ROLLBACK": 1},
              "no extra rollback success event")
        check(snaps["post"]["audit"] >= snaps["first"]["audit"] >= 1, "blocked rollback audited")
    elif case == "bad-snapshot":
        check(raw.get("tamper_rows") == 1, "restore snapshot tampered")
        check(calls.get("revoke_first") == [409, 3001], "bad snapshot blocks rollback")
        check(calls.get("revoke_repeat") == [409, 3001], "repeat blocked")
        state_is("first", status="APPLIED", rollback="PENDING", writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        state_is("post", status="APPLIED", rollback="PENDING", writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v2")
        check(snaps["post"]["audit"] >= snaps["first"]["audit"] >= 1, "bad snapshot audited")
    elif case == "rollback-drift":
        check(calls.get("revoke_first") == [409, 3001], "target drift blocks rollback")
        check(calls.get("revoke_repeat") == [409, 3001], "repeat blocked")
        state_is("first", status="APPLIED", rollback="PENDING", writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v9")
        state_is("post", status="APPLIED", rollback="PENDING", writes=["v2"],
                 journal=[["apply", "APPLIED"]], file="v9")
        check(snaps["post"]["audit"] >= snaps["first"]["audit"] >= 1, "drift audited")
    else:
        mode = raw.get("mode")
        check(raw.get("first_process_exit") == 42, "injected first process must exit 42")
        check(snaps.get("pre", {}).get("point") == mode, f"injection point {mode} recorded")
        check(calls.get("first") == [200, "partially_approved"], "first sign")
        expected_detail = "approved" if case in ("B-damage", "D-drift") else "APPLIED"
        check(calls.get("detail_cold") == [200, expected_detail],
              f"cold detail status for {case} should be {expected_detail}")
        check(raw.get("pre", {}).get("status") == snaps.get("pre", {}).get("status")
              or raw.get("pre") is None, "raw pre state consistent")
        if mode in ("A", "B", "D") and case not in ("B-damage", "D-drift"):
            state_is("pre", status="approved", signatures=2, writes=(
                [] if mode in ("A", "B") else ["v2"]), file=("v1" if mode in ("A", "B") else "v2"))
            state_is("cold", status="APPLIED", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v2")
            check(calls.get("replay") == [200, "APPLIED"], "recovery replay idempotent")
            state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v2")
            check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2}, "post event counts")
            check(snaps["post"]["audit"] == 0, "clean recovery has no audit issue")
        elif case == "C":
            state_is("pre", status="approved", signatures=2, writes=["v2"],
                     journal=[["apply", "no-receipt"]], file="v2")
            state_is("cold", status="APPLIED", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v2")
            check(calls.get("replay") == [200, "APPLIED"], "C replay idempotent")
            state_is("post", status="APPLIED", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v2")
            check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2}, "post event counts")
            check(snaps["post"]["audit"] == 0, "clean recovery has no audit issue")
        elif case == "B-damage":
            state_is("pre", status="approved", signatures=2, writes=[], journal=[], file="v1")
            state_is("cold", status="approved", signatures=2, writes=[], journal=[], file="v1")
            check(snaps["cold"]["audit"] >= 1, "damaged evidence recovery blocked + audited")
            check(calls.get("replay") == [200, "approved"], "replay remains approved, not applied")
            state_is("post", status="approved", signatures=2, writes=[], journal=[], file="v1")
            check(snaps["post"]["events"] == {"APPROVAL": 2}, "no implementation event")
            check(raw.get("damage_rows") == 1, "evidence damage applied")
        elif case == "D-drift":
            state_is("pre", status="approved", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v2")
            state_is("cold", status="approved", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v9")
            check(snaps["cold"]["audit"] >= 1, "drifted target recovery blocked + audited")
            check(calls.get("replay") == [200, "approved"], "replay remains approved")
            state_is("post", status="approved", signatures=2, writes=["v2"],
                     journal=[["apply", "APPLIED"]], file="v9")
            check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 1},
                  "no second implementation event / no overwrite")
        elif case in ("R1-damage", "R2-damage", "R3-damage"):
            check(raw.get("damage_rows") == 1, "evidence damage applied")
            state_is("pre", status="APPLIED", signatures=2, rollback="PENDING", file="v2" if mode == "R1" else "v1")
            check(calls.get("replay") == [200, "SUCCEEDED"], "rollback replay succeeds")
            state_is("post", status="APPLIED", signatures=2, rollback="ROLLED_BACK", file="v1")
            check(snaps["cold"]["rollback"] == "PENDING", "cold state still pending before replay")
            if mode == "R1":
                state_is("pre", writes=["v2"], journal=[["apply", "APPLIED"]])
                state_is("post", writes=["v2", "v1"], journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]])
            elif mode == "R2":
                state_is("pre", writes=["v2", "v1"], journal=[["apply", "APPLIED"], ["rollback", "no-receipt"]])
                state_is("post", writes=["v2", "v1"], journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]])
            else:
                state_is("pre", writes=["v2", "v1"],
                         journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]])
                state_is("post", writes=["v2", "v1"],
                         journal=[["apply", "APPLIED"], ["rollback", "SUCCEEDED"]])
            check(snaps["post"]["events"] == {"APPROVAL": 2, "IMPLEMENTATION": 2, "ROLLBACK": 2},
                  "rollback completes exactly once")
            check(snaps["post"]["audit"] >= 2, "damaged evidence recovery issues audited")
        else:
            check(False, f"unhandled fault case {case}")
    return (not reasons), reasons, details


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    cases_dir = args.cases_dir.resolve()
    results = {}
    failed = []
    for case in OLD_CASES:
        case_dir = cases_dir / case
        if not (case_dir / "raw.json").is_file():
            results[case] = {"case": case, "old_case": case, "passed": False,
                             "reasons": ["raw.json missing"], "evidence": str(case_dir)}
            failed.append(case)
            continue
        try:
            ok, reasons, details = judge_case(case, case_dir)
        except Exception as exc:  # noqa: BLE001
            ok, reasons, details = False, [f"judge exception: {type(exc).__name__}: {exc}"], {}
        results[case] = {
            "case": case, "old_case": case, "passed": bool(ok), "reasons": reasons,
            "evidence": str(case_dir), "details": details,
        }
        if not ok:
            failed.append(case)
    selected = [c for c in OLD_CASES if c in results]
    verdict = {
        "selected": len(selected), "passed": len(selected) - len(failed),
        "failed": failed, "all_passed": not failed,
        "cases": results,
        "note": "Verdicts recomputed from raw HTTP results and persisted SQLite/journal/target snapshots; no scenario pass flag is trusted.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")
    for case in OLD_CASES:
        item = results.get(case, {})
        print(f"{'PASS' if item.get('passed') else 'FAIL'} {case}" +
              ("" if item.get("passed") else " :: " + "; ".join(item.get("reasons", [])[:3])))
    print(json.dumps({"selected": len(selected), "passed": verdict["passed"], "failed": failed},
                     ensure_ascii=False))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
