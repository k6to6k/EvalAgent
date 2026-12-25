"""Run the migrated 18 fault/regression scenarios against the candidate.

Usage:
  python -B p08_18_scenarios.py --root <candidate> --out <handoff>/04_故障18项

Each case gets a persistent directory with raw HTTP results, server/wrapper
logs, and DB/journal/target snapshots at each phase.  A separate
``p08_rejudge.py`` re-derives 18/18 from those raw artifacts; this script only
executes scenarios and records what actually happened.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
from p08_scenario_lib import (  # noqa: E402
    AFTER, BEFORE, TARGET, damage_evidence, make_accounts, request as req,
    seed_pending, serve, snapshot, state,
)


def _seed(root: Path, case_dir: Path, accounts: dict) -> str:
    case_dir.mkdir(parents=True, exist_ok=True)
    cal = case_dir / "calibration.json"
    cal.write_text(json.dumps(BEFORE, ensure_ascii=False), encoding="utf-8")
    ref = seed_pending(root, case_dir / "handoff.sqlite", case_dir / "handoff.sqlite.evidence", cal)
    (case_dir / "accounts.json").write_text(
        json.dumps(list(accounts.values()), ensure_ascii=False), encoding="utf-8",
    )
    return ref


def _call(base: str, accounts: dict, ref: str, action: str = "", who: str = "Ops1",
          timeout: float = 8, reason: str = "test") -> list:
    return req(base, accounts, ref, action, who, timeout, reason)


def _write_raw(case_dir: Path, data: dict) -> None:
    (case_dir / "raw.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8",
    )


def _apply_then_checks(root: Path, out: Path, accounts: dict, case: str) -> None:
    """Seven adapted checks.py scenarios (single grace cycle, no crash)."""
    d = out / case
    if d.exists():
        shutil.rmtree(d)
    ref = _seed(root, d, accounts)
    raw: dict = {"case": case, "old_case": case, "entry": "checks.py", "calls": []}

    def call(base: str, action: str = "", who: str = "Ops1", timeout: float = 8,
             tag: str = "") -> list:
        result = _call(base, accounts, ref, action, who, timeout)
        raw["calls"].append({"tag": tag, "action": action, "who": who,
                             "timeout": timeout, "result": result})
        return result

    with serve(root, d, accounts, "delay" if case == "concurrent" else "normal") as (base, _proc):
        call(base, "approve", "QA1", tag="first")
        if case == "concurrent":
            timed = call(base, "approve", "Ops1", timeout=0.12, tag="ops1_timeout")
            with cf.ThreadPoolExecutor(5) as pool:
                repeats = list(pool.map(lambda _: _call(base, accounts, ref, "approve", "Ops1"), range(5)))
            for i, item in enumerate(repeats):
                raw["calls"].append({"tag": f"repeat{i}", "action": "approve", "who": "Ops1",
                                     "timeout": 8, "result": item})
            raw["timed"] = timed
            time.sleep(1.2)
            raw["post"] = state(d)
            snapshot(d, "post")
        elif case == "pre-drift":
            (d / "calibration.json").write_text(
                json.dumps({**BEFORE, "judge_version": "v9"}), encoding="utf-8",
            )
            failed = call(base, "approve", "Ops1", tag="second_drift")
            raw["failed"] = failed
            raw["pre"] = state(d)
            snapshot(d, "pre_restore")
            (d / "calibration.json").write_text(json.dumps(BEFORE), encoding="utf-8")
            retry = call(base, "approve", "Ops1", tag="retry")
            raw["retry"] = retry
            raw["post"] = state(d)
            snapshot(d, "post")
        else:
            second = call(base, "approve", "Ops1", tag="second")
            raw["second"] = second
            if case == "rollback-drift":
                (d / "calibration.json").write_text(
                    json.dumps({**AFTER, "judge_version": "v9"}), encoding="utf-8",
                )
            if case == "bad-snapshot":
                import sqlite3
                with sqlite3.connect(d / "calibration.json.operations.sqlite3") as conn, conn:
                    changed = conn.execute(
                        "update operation set restore_json=? where kind='apply'",
                        (json.dumps({**BEFORE, "judge_version": "v8"}),),
                    ).rowcount
                raw["tamper_rows"] = changed
            if case == "no-snapshot":
                (d / "calibration.json.operations.sqlite3").rename(d / "held.sqlite3")
            if case == "damaged":
                raw["damage_rows"] = damage_evidence(d)
            actor = "reader" if case == "nonapprover" else "Ops1"
            first_revoke = call(base, "revoke", actor, tag="revoke_first")
            raw["first"] = first_revoke
            raw["first_state"] = state(d)
            snapshot(d, "first")
            repeat = call(base, "revoke", "Ops1", tag="revoke_repeat")
            raw["repeat"] = repeat
            raw["post"] = state(d)
            snapshot(d, "post")
            raw["server_error_tail"] = [
                line[-200:] for line in (d / "server.log").read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines() if "Error:" in line
            ][-2:]
    _write_raw(d, raw)


def _fault_case(root: Path, out: Path, accounts: dict, case: str) -> None:
    """Nine adapted fault.py crash/recovery scenarios."""
    d = out / case
    if d.exists():
        shutil.rmtree(d)
    mode = case.split("-")[0]
    ref = _seed(root, d, accounts)
    raw: dict = {"case": case, "old_case": case, "entry": "fault.py", "mode": mode, "calls": []}

    def call(base: str, action: str = "", who: str = "Ops1", timeout: float = 8,
             tag: str = "") -> list:
        result = _call(base, accounts, ref, action, who, timeout)
        raw["calls"].append({"tag": tag, "action": action, "who": who,
                             "timeout": timeout, "result": result})
        return result

    with serve(root, d, accounts, mode) as (base, proc):
        call(base, "approve", "QA1", tag="first")
        rs = call(base, "approve", "Ops1", tag="second_or_apply")
        raw["second_or_apply"] = rs
        if mode.startswith("R"):
            if rs == [200, "APPLIED"]:
                rev = call(base, "revoke", "Ops1", tag="revoke")
                raw["revoke"] = rev
        code = proc.wait(timeout=10)
        raw["first_process_exit"] = code
    raw["pre"] = state(d)
    snapshot(d, "pre")
    if case.endswith("damage"):
        raw["damage_rows"] = damage_evidence(d)
    if case.endswith("drift"):
        (d / "calibration.json").write_text(
            json.dumps({**AFTER, "judge_version": "v9"}), encoding="utf-8",
        )
    with serve(root, d, accounts, "normal") as (base, _proc2):
        detail = call(base, "", timeout=8, tag="detail_cold")
        raw["detail"] = detail
        raw["cold"] = state(d)
        snapshot(d, "cold")
        replay = call(base, "revoke" if mode.startswith("R") else "approve", "Ops1", tag="replay")
        raw["replay"] = replay
        raw["post"] = state(d)
        snapshot(d, "post")
        raw["server_error_tail"] = [
            line[-200:] for line in (d / "server.log").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines() if "Error:" in line
        ][-2:]
    _write_raw(d, raw)


def _legacy(root: Path, out: Path, accounts: dict) -> None:
    """Migrated legacy: an old pending order survives restart at 1/2 with zero writes."""
    d = out / "legacy"
    if d.exists():
        shutil.rmtree(d)
    ref = _seed(root, d, accounts)
    raw: dict = {"case": "legacy", "old_case": "legacy", "entry": "legacy(pending+restart)",
                 "calls": []}

    def call(base: str, action: str = "", who: str = "Ops1", timeout: float = 8,
             tag: str = "") -> list:
        result = _call(base, accounts, ref, action, who, timeout)
        raw["calls"].append({"tag": tag, "action": action, "who": who,
                             "timeout": timeout, "result": result})
        return result

    with serve(root, d, accounts, "normal") as (base, _proc):
        raw["first"] = call(base, "approve", "QA1", tag="first")
        raw["pre"] = state(d)
        snapshot(d, "pre")
    with serve(root, d, accounts, "normal") as (base, _proc):
        raw["restart_query"] = call(base, "", tag="restart_query")
        raw["restart_state"] = state(d)
        snapshot(d, "restart")
        raw["second"] = call(base, "approve", "Ops1", tag="second")
        raw["post"] = state(d)
        snapshot(d, "post")
    with serve(root, d, accounts, "normal") as (base, _proc):
        raw["final_query"] = call(base, "", tag="final_query")
        raw["repeat"] = call(base, "approve", "Ops1", tag="repeat")
        raw["final_state"] = state(d)
        snapshot(d, "final")
    _write_raw(d, raw)


def _parallel(root: Path, out: Path, accounts: dict) -> None:
    d = out / "parallel"
    if d.exists():
        shutil.rmtree(d)
    ref = _seed(root, d, accounts)
    raw: dict = {"case": "parallel", "old_case": "parallel", "entry": "legacy.py(parallel)",
                 "calls": []}
    with serve(root, d, accounts, "normal") as (base, _proc):
        raw["first"] = req(base, accounts, ref, "approve", "QA1")
        with cf.ThreadPoolExecutor(5) as pool:
            responses = list(pool.map(lambda _: req(base, accounts, ref, "approve", "Ops1"), range(5)))
        raw["responses"] = responses
        raw["post"] = state(d)
        snapshot(d, "post")
    _write_raw(d, raw)


ALL = [
    "legacy", "parallel", "concurrent", "pre-drift", "damaged", "nonapprover",
    "no-snapshot", "bad-snapshot", "rollback-drift",
    "B-damage", "D-drift", "A", "B", "C", "D", "R1-damage", "R2-damage", "R3-damage",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--only", nargs="*", default=None)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    accounts = make_accounts()
    selected = args.only or ALL
    failures = []
    for case in selected:
        started = time.time()
        try:
            if case == "legacy":
                _legacy(root, out, accounts)
            elif case == "parallel":
                _parallel(root, out, accounts)
            elif case in {"concurrent", "pre-drift", "damaged", "nonapprover",
                          "no-snapshot", "bad-snapshot", "rollback-drift"}:
                _apply_then_checks(root, out, accounts, case)
            elif case in ALL:
                _fault_case(root, out, accounts, case)
            else:
                raise ValueError(f"unknown case: {case}")
            print(f"OK {case} ({time.time() - started:.1f}s)", flush=True)
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            failures.append({"case": case, "error": f"{type(exc).__name__}: {exc}"})
            print(f"FAIL {case}: {type(exc).__name__}: {exc}", flush=True)
    manifest = {
        "root": str(root), "selected": selected, "failures": failures,
        "old_to_new": {case: case for case in ALL},
        "note": "Raw outcomes are recorded per case; pass/fail is decided only by p08_rejudge.py from persisted artifacts.",
    }
    (out / "run_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
