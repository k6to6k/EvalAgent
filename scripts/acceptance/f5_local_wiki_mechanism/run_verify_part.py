"""F5 continuation from the already APPLIED proposal (steps 20-53).

The first verification/start attempt used the current candidate's shorter
data/wiki_e2e/QA-D3 file, whose sha256 prefix (1c7b9f34...) does not match the
historical baseline's dataset version (9f255200...).  The real API correctly
rejected it with VERIFICATION_METRIC_MISMATCH.  This run uses the baseline-
consistent QA-D3 file copied from the historical local stack
(f5/assets/QA-D3.cases.jsonl, sha256 9f255200622a7c2b...).
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_main_flow as B  # noqa: E402

F5 = B.F5
QA1 = B.login("QA1")
OPS = B.login("Ops1")
EVID = B.EVID


def find_applied():
    items = B.call(QA1, "GET", "/api/v1/change-requests?limit=50")["body"]["data"]["items"]
    for it in items:
        if it.get("title") == "PROP-RUN-20261224-0002-01" and it.get("status") == "APPLIED":
            return B.get_detail(QA1, it["chg_id"])
    return None


def main() -> int:
    d = find_applied()
    if d is None:
        raise SystemExit("no APPLIED PROP-RUN-20261224-0002-01 found")
    ref = d["chg_id"]
    print("PROPOSAL", d["title"], ref, "status", d["status"], flush=True)
    pre = {"captured_at": B.now_iso(), "proposal_ref": ref, "proposal_title": d["title"],
           "target": B.target_state(), "counts": B.db_counts(), "archive": B.archive_rows(),
           "gain_verification": d.get("gain_verification")}
    B.step("20_pre_verify_state", pre)

    # 3) Start locked two-period (local 90s mechanism) gain observation.
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/start",
               {"reason": "F5 local mechanism two-period observation; formal=false; 90s local windows"}, timeout=240)
    gv_start = B.gv(r)
    detail_start = B.get_detail(QA1, ref)
    cycles = gv_start.get("cycles") or []
    start_at = B.now_iso()
    B.step("20_verification_start", {"request": {"actor": "QA1", "reason": "F5 local mechanism two-period observation; formal=false; 90s local windows"},
                                     "http_result": r, "cycles": cycles, "observations": gv_start.get("observations"),
                                     "state": gv_start.get("state"), "status": gv_start.get("status"),
                                     "proposal_status": detail_start.get("status"),
                                     "target_sha": B.target_state()["sha256"], "counts": B.db_counts()})
    B.step("21_after_start_readback", {"captured_at": start_at, "gain_verification": detail_start.get("gain_verification"),
                                       "verification_progress": detail_start.get("verification_progress"),
                                       "retest_state": detail_start.get("retest_state")})
    if not cycles or len(cycles) != 2:
        print("START NOT OK:", json.dumps(r, ensure_ascii=False)[:1500], flush=True)
        return 1

    # early advance tick
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/advance",
               {"reason": "F5 local mechanism early scheduler tick"}, timeout=120)
    gv_early = B.gv(r)
    early_obs = gv_early.get("observations") or []
    next_legal = cycles[1]["starts_at"] if len(early_obs) < 2 else cycles[-1]["ends_at"]
    B.step("22_advance_pending_before_cycle2", {"http_result": r, "state": gv_early.get("state"), "status": gv_early.get("status"),
                                                "observations": early_obs, "cycles": gv_early.get("cycles"),
                                                "next_legal_advance_at": next_legal,
                                                "note": "observation-2 must not start before its locked starts_at",
                                                "retest_ledger": B.retest_ledger_rows()})

    # duplicate start replay while VERIFYING
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/start",
               {"reason": "F5 local mechanism duplicate start replay"}, timeout=120)
    gv_dup_start = B.gv(r)
    B.step("23_duplicate_start", {"http_result": r, "state": gv_dup_start.get("state"), "status": gv_dup_start.get("status"),
                                  "cycles": gv_dup_start.get("cycles"), "observations": gv_dup_start.get("observations"),
                                  "same_cycles_as_first_start": (gv_dup_start.get("cycles") == cycles),
                                  "retest_requests": len(B.retest_ledger_rows())})
    if (gv_dup_start.get("cycles") or []) != cycles:
        print("WARN: duplicate start changed cycles!", flush=True)

    # premature verdict
    r = B.call(OPS, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/verdict",
               {"verdict": "CONFIRMED", "reason": "F5 negative: premature verdict while windows still open"}, timeout=60)
    B.step("24_verdict_too_early", {"request": {"actor": "Ops1", "verdict": "CONFIRMED"}, "http_result": r,
                                    "detail_state": B.get_detail(QA1, ref).get("status")})

    # manual retest before rollback
    r = B.call(OPS, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/retest",
               {"reason": "F5 negative: manual retest before successful revoke"}, timeout=60)
    B.step("25_retest_before_rollback", {"request": {"actor": "Ops1"}, "http_result": r,
                                         "rollback_status": B.get_detail(QA1, ref).get("rollback_status")})

    # wait for observation-2 locked start
    s2 = datetime.fromisoformat(cycles[1]["starts_at"].replace("Z", "+00:00"))
    wait = (s2 - datetime.now(timezone.utc)).total_seconds() + 2.0
    if wait > 0:
        print(f"waiting {wait:.1f}s for observation-2 window start", flush=True)
        time.sleep(wait)
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/advance",
               {"reason": "F5 local mechanism dispatch observation-2"}, timeout=240)
    gv_obs2 = B.gv(r)
    obs2 = gv_obs2.get("observations") or []
    next_legal2 = cycles[-1]["ends_at"] if not (gv_obs2.get("state") == "ARCHIVED") else None
    B.step("26_advance_obs2", {"http_result": r, "state": gv_obs2.get("state"), "status": gv_obs2.get("status"),
                               "observations": obs2, "cycles": gv_obs2.get("cycles"),
                               "next_legal_advance_at": next_legal2,
                               "retest_ledger": B.retest_ledger_rows()})

    # wait for last locked cycle end, then advance to auto evaluate/archive
    e2 = datetime.fromisoformat(cycles[-1]["ends_at"].replace("Z", "+00:00"))
    wait = (e2 - datetime.now(timezone.utc)).total_seconds() + 2.0
    if wait > 0:
        print(f"waiting {wait:.1f}s for observation-2 window end", flush=True)
        time.sleep(wait)
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/advance",
               {"reason": "F5 local mechanism final scheduler tick"}, timeout=240)
    gv_arch = B.gv(r)
    detail_arch = B.get_detail(QA1, ref)
    archive_api = B.call(QA1, "GET", "/api/v1/evolution/archive", timeout=60)
    B.step("27_advance_archived", {"http_result": r, "state": gv_arch.get("state"), "status": gv_arch.get("status"),
                                   "archive": gv_arch.get("archive"), "observations": gv_arch.get("observations"),
                                   "proposal_status": detail_arch.get("status"),
                                   "rollback_status": detail_arch.get("rollback_status"),
                                   "target_sha": B.target_state()["sha256"]})
    B.step("28_archive_api_after_archive", archive_api)
    B.save("29_db_snapshot_after_archive", B.snapshot_db("after_archive.sqlite"))
    B.step("30_after_archive_readback", {"proposal": {k: detail_arch.get(k) for k in (
        "chg_id", "title", "status", "rollback_status", "retest_state", "gain_verification",
        "verification_progress", "actions")}, "archive_rows": B.archive_rows(),
        "target": B.target_state(), "counts": B.db_counts()})

    # duplicate advance / start after archive
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/advance",
               {"reason": "F5 duplicate advance after archive"}, timeout=120)
    B.step("31_duplicate_advance_after_archive", {"http_result": r, "state": B.gv(r).get("state"), "status": B.gv(r).get("status"),
                                                  "archive": B.gv(r).get("archive"), "counts": B.db_counts(),
                                                  "retest_requests": len(B.retest_ledger_rows())})
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/start",
               {"reason": "F5 duplicate start after archive"}, timeout=120)
    B.step("32_duplicate_start_after_archive", {"http_result": r, "state": B.gv(r).get("state"), "status": B.gv(r).get("status"),
                                                "archive": B.gv(r).get("archive"), "counts": B.db_counts(),
                                                "retest_requests": len(B.retest_ledger_rows())})

    # collect real observation evidence
    obs_evidence = {"captured_at": B.now_iso(), "retest_ledger": B.retest_ledger_rows(), "requests": []}
    req_root = B.RT / "retests" / "requests"
    if req_root.is_dir():
        for d in sorted(req_root.iterdir()):
            if not d.is_dir():
                continue
            rec = {"dir": d.name, "report_store": None, "run_json": None}
            rs = d / "report_store.db"
            if rs.is_file():
                con = B._readonly_conn(rs)
                try:
                    tasks = con.execute("select count(*) from eval_tasks").fetchone()[0]
                    batches = con.execute("select count(*) from eval_batches").fetchone()[0]
                    rec["report_store"] = {"path": str(rs), "sha256": B.sha256_file(rs), "eval_tasks": tasks, "eval_batches": batches}
                    row = con.execute("select batch_id,payload from eval_batches order by rowid desc limit 1").fetchone()
                    if row:
                        payload = json.loads(row[1])
                        rec["report_store"]["batch_id"] = row[0]
                        rec["report_store"]["scope"] = payload.get("scope")
                        rec["report_store"]["status"] = payload.get("status")
                        rec["report_store"]["results_count"] = len(payload.get("results") or [])
                finally:
                    con.close()
            runs = sorted((d / "runs").glob("RUN-*.json")) if (d / "runs").is_dir() else []
            if runs:
                rj = json.loads(runs[0].read_text(encoding="utf-8"))
                m = next((x for x in rj.get("metrics", []) if x.get("metric_id") == "recall_multi_hop"), None)
                rec["run_json"] = {
                    "path": str(runs[0]), "sha256": B.sha256_file(runs[0]), "run_id": rj.get("run_id"),
                    "formal": rj.get("formal"), "n": rj.get("n"), "counts": rj.get("counts"),
                    "versions": rj.get("versions"), "system": rj.get("system"),
                    "recall_multi_hop": {k: m.get(k) for k in ("value", "status", "sample", "qualification", "record_kind")} if m else None,
                }
            log = d / "runner.log"
            if log.is_file():
                rec["runner_log"] = log.read_text(encoding="utf-8", errors="replace")[:1200]
            obs_evidence["requests"].append(rec)
    B.step("33_observation_evidence", obs_evidence)
    B.save("33b_db_snapshot_with_archive", B.snapshot_db("with_archive.sqlite"))

    # 4) Ops1 revoke
    pre_revoke_sha = B.target_state()["sha256"]
    r = B.call(OPS, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/revoke",
               {"reason": B.REVOKE_REASON}, timeout=300)
    d_rev = B.get_detail(QA1, ref)
    restored_sha = B.target_state()["sha256"]
    B.step("34_revoke_ops1", {"request": {"actor": "Ops1", "reason": B.REVOKE_REASON}, "http_result": r,
                              "target_sha_before": pre_revoke_sha, "target_sha_after": restored_sha,
                              "status": d_rev.get("status"), "rollback_status": d_rev.get("rollback_status"),
                              "retest_state": d_rev.get("retest_state"), "retest": d_rev.get("retest"),
                              "rollback_result": d_rev.get("rollback_result"), "counts": B.db_counts()})
    B.step("35_target_restored", B.target_state())
    B.step("36_ledger_after_rollback", {"operations": B.target_ledger_rows()})
    archive_after_rollback = B.call(QA1, "GET", "/api/v1/evolution/archive", timeout=60)
    B.step("37_archive_api_after_rollback", archive_after_rollback)
    B.save("38_db_snapshot_after_rollback", B.snapshot_db("after_rollback.sqlite"))
    B.step("39_after_revoke_readback", {"proposal": {k: d_rev.get(k) for k in (
        "chg_id", "title", "status", "rollback_status", "retest_state", "retest", "rollback_recovery",
        "gain_verification", "verification_progress", "allowed_actions")},
        "archive_rows": B.archive_rows(), "target": B.target_state(), "counts": B.db_counts(),
        "retest_ledger": B.retest_ledger_rows()})

    # duplicate revoke
    before_dup_counts = B.db_counts()
    r = B.call(OPS, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/revoke",
               {"reason": B.REVOKE_REASON}, timeout=120)
    B.step("40_duplicate_revoke", {"request": {"actor": "Ops1", "reason": B.REVOKE_REASON, "replay": "exact"}, "http_result": r,
                                   "counts_before": before_dup_counts, "counts_after": B.db_counts(),
                                   "target_sha": B.target_state()["sha256"],
                                   "retest_requests": len(B.retest_ledger_rows()),
                                   "archive_rows": B.archive_rows()})

    # manual retest replay
    r = B.call(OPS, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/retest",
               {"reason": "F5 local mechanism manual retest replay after archived recovery"}, timeout=120)
    B.step("41_manual_retest_replay", {"http_result": r, "counts": B.db_counts(),
                                       "retest_requests": len(B.retest_ledger_rows()),
                                       "target_sha": B.target_state()["sha256"]})

    # advance after rollback
    r = B.call(QA1, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/verification/advance",
               {"reason": "F5 negative: advance gain observation after rollback"}, timeout=60)
    B.step("42_advance_after_rollback", {"http_result": r, "status": B.get_detail(QA1, ref).get("status")})

    # archive filters & report center
    filters = {}
    for q in ["", "?record_type=falsified_archive", "?record_type=rollback_recovery_archive",
              "?record_type=verification_record", "?record_type=gain_archive", "?benefit_status=falsified"]:
        key = q or "(all)"
        filters[key] = B.call(QA1, "GET", "/api/v1/evolution/archive" + q, timeout=60)
    B.step("43_archive_filters", filters)
    reports = {"list": B.call(QA1, "GET", "/api/v1/reports?limit=20", timeout=60),
               "summary": B.call(QA1, "GET", "/api/v1/reports/summary", timeout=60),
               "runs": B.call(QA1, "GET", "/api/v1/runs?limit=20", timeout=60),
               "loops": B.call(QA1, "GET", "/api/v1/evolution/loops", timeout=60)}
    B.step("44_report_center", reports)

    # 5) restart formal server
    pre_restart = {"at": B.now_iso(), "target": B.target_state(), "counts": B.db_counts(),
                   "archive": B.archive_rows(), "retest_requests": len(B.retest_ledger_rows()),
                   "proposal": {k: B.get_detail(QA1, ref).get(k) for k in (
                       "chg_id", "title", "status", "rollback_status", "retest_state", "gain_verification")}}
    B.step("45_pre_restart_state", pre_restart)
    B.save("45b_db_snapshot_before_restart", B.snapshot_db("before_restart.sqlite"))
    restart = subprocess.run([sys.executable, str(F5 / "stack_ctl.py"), "restart-formal", "--mode", "new"],
                             capture_output=True, text=True, timeout=180)
    B.step("46_restart_command", {"returncode": restart.returncode, "stdout": restart.stdout[-1500:],
                                  "stderr": restart.stderr[-1500:]})
    if restart.returncode != 0:
        raise SystemExit("formal restart failed")
    # old token should be rejected after restart (session state is in-memory)
    old_token_check = B.call(QA1, "GET", "/api/v1/change-requests?limit=1", timeout=30)
    qa2 = B.login("QA1")
    ops2 = B.login("Ops1")
    post_detail = B.get_detail(qa2, ref)
    archive_post = B.call(qa2, "GET", "/api/v1/evolution/archive", timeout=60)
    B.save("47_db_snapshot_after_restart", B.snapshot_db("after_restart.sqlite"))
    B.step("48_post_restart_readback", {"old_token_after_restart": old_token_check,
                                        "restart_health": B.call(qa2, "GET", "/api/v1/health", timeout=30),
                                        "proposal": {k: post_detail.get(k) for k in (
                                            "chg_id", "title", "status", "rollback_status", "retest_state",
                                            "gain_verification", "verification_progress")},
                                        "target": B.target_state(), "counts": B.db_counts(),
                                        "archive_rows": B.archive_rows(), "retest_requests": len(B.retest_ledger_rows()),
                                        "archive_api": archive_post})
    r = B.call(ops2, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/revoke",
               {"reason": B.REVOKE_REASON}, timeout=120)
    B.step("49_post_restart_duplicate_revoke", {"http_result": r, "counts": B.db_counts(),
                                                "retest_requests": len(B.retest_ledger_rows()),
                                                "target_sha": B.target_state()["sha256"]})
    r = B.call(ops2, "POST", f"/api/v1/change-requests/{B.requests.utils.quote(ref, safe='')}/retest",
               {"reason": "F5 local mechanism post-restart manual retest replay"}, timeout=120)
    B.step("50_post_restart_manual_retest", {"http_result": r, "counts": B.db_counts(),
                                             "retest_requests": len(B.retest_ledger_rows()),
                                             "archive_rows": B.archive_rows()})
    B.step("51_post_restart_archive_filters", {
        "falsified": B.call(qa2, "GET", "/api/v1/evolution/archive?record_type=falsified_archive", timeout=60),
        "rollback_recovery": B.call(qa2, "GET", "/api/v1/evolution/archive?record_type=rollback_recovery_archive", timeout=60),
    })
    B.step("52_post_restart_report_center", {"list": B.call(qa2, "GET", "/api/v1/reports?limit=20", timeout=60),
                                             "summary": B.call(qa2, "GET", "/api/v1/reports/summary", timeout=60)})

    final_detail = B.get_detail(qa2, ref)
    target_ops = B.target_ledger_rows()
    apply_op = next((o for o in target_ops if o.get("kind") == "apply" and o.get("proposal") == ref), {})
    rollback_op = next((o for o in reversed(target_ops) if o.get("kind") == "rollback" and o.get("proposal") == ref), {})
    pre_evidence = json.loads((EVID / "10_pre_state.json").read_text(encoding="utf-8"))
    apply_evidence = json.loads((EVID / "14_approve_ops1_applied.json").read_text(encoding="utf-8"))
    proposal_run_id = re.sub(r"^PROP-(.*)-\d+$", r"\1", final_detail.get("title") or "")
    summary = {
        "schema": "f5.local-wiki-mechanism-flow.v1",
        "candidate_head": "4643aab536562e600d4fac765539c92eb463ee7a",
        "mode": {"formal": False, "allow_unreportable": True,
                 "label": "local wiki mechanism mode; NOT FastGPT; NOT formal gain; local 90s observation windows are NOT official two-period periods"},
        "proposal_ref": ref, "proposal_title": final_detail.get("title"),
        "run_id": proposal_run_id,
        "dataset_asset": {"path": str(F5 / "assets" / "QA-D3.cases.jsonl"),
                          "sha256": B.sha256_file(F5 / "assets" / "QA-D3.cases.jsonl"),
                          "note": "historical local-stack QA-D3 matching baseline dataset_version 9f255200622a7c2b; candidate data/wiki_e2e/QA-D3.cases.jsonl is a different 7105-byte file (1c7b9f34...)"},
        "target_before_sha256": pre_evidence["target"]["sha256"],
        "target_after_apply_sha256": apply_evidence["target_sha_after"],
        "executor_version_digests": {"before": apply_op.get("before_version"), "after": apply_op.get("after_version")},
        "target_restored_sha256": B.target_state()["sha256"],
        "cycles": cycles,
        "next_legal_advance_observations": {"after_cycle1_pending": next_legal, "after_cycle2_pending": next_legal2},
        "final_status": final_detail.get("status"),
        "final_rollback_status": final_detail.get("rollback_status"),
        "final_retest_state": final_detail.get("retest_state"),
        "final_gain_verification": final_detail.get("gain_verification"),
        "final_counts": B.db_counts(),
        "archive_rows": B.archive_rows(),
        "retest_ledger": B.retest_ledger_rows(),
        "target_ledger": B.target_ledger_rows(),
        "archive_api_final": B.call(qa2, "GET", "/api/v1/evolution/archive", timeout=60)["body"],
        "completed_at": B.now_iso(),
    }
    B.step("53_final_summary", summary)
    print("F5_MAIN_FLOW_DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
