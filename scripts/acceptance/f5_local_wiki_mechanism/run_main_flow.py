"""F5 real local HTTP business flow on candidate 4643aab.

Local mechanism mode: formal=false + allow_unreportable=true, wiki_zh target,
local 90s observation windows.  NOT FastGPT, NOT formal gain, NOT official
two-period acceptance.  All writes go through the formal HTTP API; the only
direct DB operations here are read-only snapshots for evidence.

Run after stack_ctl.py start --mode new and run_g3.py (second proposal).
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone

import requests

F5 = pathlib.Path(__import__("os").environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
RT = F5 / "runtime_new"
BASE = "http://127.0.0.1:28127"
EVID = F5 / "evidence"
DB = RT / "formal.sqlite"
TARGET = RT / "targets" / "wiki_retrieval_config.json"
LEDGER = RT / "targets" / "wiki_retrieval_config.json.operations.sqlite3"
RETEST_LEDGER = RT / "retests" / "retest_ledger.sqlite3"

QA1_NOTE = "F5 local mechanism: QA1 quality approval"
OPS1_NOTE = "F5 local mechanism: Ops1 ops approval"
REVOKE_REASON = "F5 local mechanism: Ops1 revoke after two-period falsified archive"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def save(name: str, obj) -> None:
    EVID.mkdir(parents=True, exist_ok=True)
    (EVID / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target_state() -> dict:
    return {"path": str(TARGET), "sha256": sha256_file(TARGET),
            "content": json.loads(TARGET.read_text(encoding="utf-8"))}


def _readonly_conn(path: pathlib.Path) -> sqlite3.Connection:
    return sqlite3.connect("file:" + str(path).replace("\\", "/") + "?mode=ro", uri=True)


def snapshot_db(name: str) -> dict:
    dst = EVID / "db_snapshots" / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    con = _readonly_conn(DB)
    out = sqlite3.connect(dst)
    try:
        con.backup(out)
    finally:
        out.close(); con.close()
    return {"snapshot": str(dst), "sha256": sha256_file(dst)}


def db_counts() -> dict:
    tables = ["change_request", "change_approval", "proposal_lifecycle_event", "evolution_archive",
              "rollback_recovery_archive", "report", "run", "evidence", "handoff_recovery_audit"]
    con = _readonly_conn(DB)
    try:
        present = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        return {t: (int(con.execute(f"select count(*) from {t}").fetchone()[0]) if t in present else None)
                for t in tables}
    finally:
        con.close()


def retest_ledger_rows() -> list[dict]:
    if not RETEST_LEDGER.is_file():
        return []
    con = _readonly_conn(RETEST_LEDGER)
    con.row_factory = sqlite3.Row
    try:
        rows = []
        for row in con.execute("select * from retest_requests order by created_at"):
            d = dict(row)
            try:
                req = json.loads(d.pop("request_json"))
                d["request_binding"] = req.get("binding")
                d["request_cycle"] = req.get("cycle")
                d["request_fingerprint_saved"] = req.get("fingerprint")
            except Exception:  # noqa: BLE001
                pass
            rows.append(d)
        return rows
    finally:
        con.close()


def target_ledger_rows() -> list[dict]:
    if not LEDGER.is_file():
        return []
    con = _readonly_conn(LEDGER)
    con.row_factory = sqlite3.Row
    try:
        rows = []
        for row in con.execute("select * from operation order by rowid"):
            d = dict(row)
            try:
                d["receipt"] = json.loads(d["receipt"]) if d.get("receipt") else None
            except Exception:  # noqa: BLE001
                pass
            try:
                d["restore"] = json.loads(d["restore_json"]) if d.get("restore_json") else None
            except Exception:  # noqa: BLE001
                pass
            rows.append(d)
        return rows
    finally:
        con.close()


def archive_rows(snapshot: pathlib.Path | None = None) -> dict:
    con = _readonly_conn(snapshot or DB)
    con.row_factory = sqlite3.Row
    try:
        data = {}
        for t in ("evolution_archive", "rollback_recovery_archive"):
            try:
                data[t] = [dict(r) for r in con.execute(f"select * from {t} order by 1")]
            except Exception as exc:  # noqa: BLE001
                data[t] = {"error": str(exc)}
        return data
    finally:
        con.close()


def login(username: str) -> requests.Session:
    acc = {a["username"]: a["password"] for a in json.loads((RT / "accounts.json").read_text(encoding="utf-8"))}
    s = requests.Session(); s.trust_env = False
    r = s.post(BASE + "/api/v1/auth/login", json={"username": username, "password": acc[username]}, timeout=30)
    r.raise_for_status()
    return s


def call(s: requests.Session, method: str, path: str, body: dict | None = None, *, timeout: float = 180.0):
    t0 = time.time()
    try:
        r = s.request(method, BASE + path, json=body, timeout=timeout)
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {"raw": r.text[:2000]}
        return {"http": r.status_code, "body": data, "elapsed_s": round(time.time() - t0, 2),
                "at": now_iso()}
    except Exception as exc:  # noqa: BLE001
        return {"http": 0, "error": f"{type(exc).__name__}: {str(exc)[:500]}",
                "elapsed_s": round(time.time() - t0, 2), "at": now_iso()}


def get_detail(s: requests.Session, ref: str) -> dict:
    r = call(s, "GET", "/api/v1/change-requests/" + requests.utils.quote(ref, safe=""), timeout=60)
    if r["http"] != 200:
        raise RuntimeError(f"detail read failed: {r}")
    return r["body"]["data"]


def gv(resp: dict) -> dict:
    return ((resp.get("body") or {}).get("data") or {}).get("gain_verification") or {}


def step(name: str, obj: dict) -> None:
    save(name + ".json", obj)
    msg = ""
    if "http" in obj:
        msg = f"http={obj['http']} elapsed={obj.get('elapsed_s')}"
    print(f"[{name}] {msg}", flush=True)


def main() -> int:
    qa = login("QA1")
    ops = login("Ops1")
    stamp = now_iso()
    # 0) discover the valid pending proposal (second real G3 run, 0002).
    items = call(qa, "GET", "/api/v1/change-requests?limit=50")["body"]["data"]["items"]
    chosen = None
    for it in items:
        if it.get("status") == "pending":
            d = get_detail(qa, it["chg_id"])
            if (d.get("signing_preflight") or {}).get("supported") is True:
                chosen = d
                break
    if chosen is None:
        raise SystemExit("no valid pending proposal to drive")
    ref = chosen["chg_id"]
    print("PROPOSAL", chosen["title"], ref, "risk", chosen["risk_level"], flush=True)

    pre = {"at": stamp, "proposal_ref": ref, "proposal_title": chosen["title"],
           "target": target_state(), "counts": db_counts(),
           "archive": archive_rows(), "archive_api": call(qa, "GET", "/api/v1/evolution/archive")["body"]}
    step("10_pre_state", pre)

    # 1) QA1 first signature -> partially_approved, target must not change yet.
    before_sha = target_state()["sha256"]
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": QA1_NOTE}, timeout=120)
    d = get_detail(qa, ref)
    step("11_approve_qa1", {"request": {"actor": "QA1", "note": QA1_NOTE}, "http_result": r,
                            "target_sha_before": before_sha, "target_sha_after": target_state()["sha256"],
                            "status": d.get("status"), "current_approvals": d.get("current_approvals"),
                            "allowed_actions": d.get("allowed_actions"), "counts": db_counts()})

    # duplicate callback: exact same actor + decision + note -> idempotent; different note -> conflict.
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": QA1_NOTE}, timeout=60)
    d_exact = get_detail(qa, ref)
    step("12_duplicate_qa1_exact", {"request": {"actor": "QA1", "note": QA1_NOTE, "replay": "exact"}, "http_result": r,
                                    "status": d_exact.get("status"), "current_approvals": d_exact.get("current_approvals"),
                                    "counts": db_counts(), "target": target_state()["sha256"]})
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": QA1_NOTE + " (different note)"}, timeout=60)
    d_conf = get_detail(qa, ref)
    step("13_duplicate_qa1_conflict", {"request": {"actor": "QA1", "note": QA1_NOTE + " (different note)"}, "http_result": r,
                                       "status": d_conf.get("status"), "current_approvals": d_conf.get("current_approvals"),
                                       "counts": db_counts(), "target": target_state()["sha256"]})

    # 2) Ops1 second (distinct role) signature -> APPLIED + real target write.
    before_sha = target_state()["sha256"]
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": OPS1_NOTE}, timeout=180)
    d_applied = get_detail(qa, ref)
    after_target = target_state()
    step("14_approve_ops1_applied", {"request": {"actor": "Ops1", "note": OPS1_NOTE}, "http_result": r,
                                     "target_sha_before": before_sha, "target_sha_after": after_target["sha256"],
                                     "status": d_applied.get("status"), "rollback_status": d_applied.get("rollback_status"),
                                     "current_approvals": d_applied.get("current_approvals"),
                                     "allowed_actions": d_applied.get("allowed_actions"),
                                     "implementation_result": d_applied.get("implementation_result"),
                                     "retest_state": d_applied.get("retest_state"), "counts": db_counts()})
    step("15_target_after_apply", after_target)
    if target_state()["sha256"] == before_sha:
        raise SystemExit("target did not change after Ops1 approval; cannot continue")
    save("15b_db_snapshot_after_apply", snapshot_db("after_apply.sqlite"))
    step("16_ledger_after_apply", {"operations": target_ledger_rows()})

    # duplicate callback after APPLIED.
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": OPS1_NOTE}, timeout=60)
    d_dup = get_detail(qa, ref)
    step("17_duplicate_ops1_exact", {"request": {"actor": "Ops1", "note": OPS1_NOTE, "replay": "exact"}, "http_result": r,
                                     "status": d_dup.get("status"), "rollback_status": d_dup.get("rollback_status"),
                                     "counts": db_counts(), "target": target_state()["sha256"]})
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/approve", {"note": OPS1_NOTE + " (different note)"}, timeout=60)
    d_dup2 = get_detail(qa, ref)
    step("18_duplicate_ops1_conflict", {"request": {"actor": "Ops1", "note": OPS1_NOTE + " (different note)"}, "http_result": r,
                                        "status": d_dup2.get("status"), "counts": db_counts(), "target": target_state()["sha256"]})
    save("19_after_apply_readback", d_applied)

    # 3) Start locked two-period (local 90s mechanism) gain observation.
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/start",
             {"reason": "F5 local mechanism two-period observation; formal=false; 90s local windows"}, timeout=240)
    gv_start = gv(r)
    detail_start = get_detail(qa, ref)
    cycles = gv_start.get("cycles") or []
    start_at = now_iso()
    step("20_verification_start", {"request": {"actor": "QA1", "reason": "F5 local mechanism two-period observation; formal=false; 90s local windows"},
                                   "http_result": r, "cycles": cycles, "observations": gv_start.get("observations"),
                                   "state": gv_start.get("state"), "status": gv_start.get("status"),
                                   "proposal_status": detail_start.get("status"),
                                   "target_sha": target_state()["sha256"], "counts": db_counts()})
    step("21_after_start_readback", {"captured_at": start_at, "gain_verification": detail_start.get("gain_verification"),
                                     "verification_progress": detail_start.get("verification_progress"),
                                     "retest_state": detail_start.get("retest_state")})
    if not cycles or len(cycles) != 2:
        raise SystemExit(f"expected 2 locked cycles, got {cycles}")

    # early advance tick: must be PENDING and must NOT launch observation-2 early.
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/advance",
             {"reason": "F5 local mechanism early scheduler tick"}, timeout=120)
    gv_early = gv(r)
    early_obs = gv_early.get("observations") or []
    next_legal = cycles[1]["starts_at"] if len(early_obs) < 2 else cycles[-1]["ends_at"]
    step("22_advance_pending_before_cycle2", {"http_result": r, "state": gv_early.get("state"), "status": gv_early.get("status"),
                                              "observations": early_obs, "cycles": gv_early.get("cycles"),
                                              "next_legal_advance_at": next_legal,
                                              "note": "observation-2 must not start before its locked starts_at",
                                              "retest_ledger": retest_ledger_rows()})

    # duplicate start replay while VERIFYING: no new cycles, no duplicate task.
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/start",
             {"reason": "F5 local mechanism duplicate start replay"}, timeout=120)
    gv_dup_start = gv(r)
    step("23_duplicate_start", {"http_result": r, "state": gv_dup_start.get("state"), "status": gv_dup_start.get("status"),
                                "cycles": gv_dup_start.get("cycles"), "observations": gv_dup_start.get("observations"),
                                "same_cycles_as_first_start": (gv_dup_start.get("cycles") == cycles),
                                "retest_requests": len(retest_ledger_rows())})
    if (gv_dup_start.get("cycles") or []) != cycles:
        print("WARN: duplicate start changed cycles!", flush=True)

    # premature verdict: must be rejected (window still open / evidence incomplete).
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/verdict",
             {"verdict": "CONFIRMED", "reason": "F5 negative: premature verdict while windows still open"}, timeout=60)
    step("24_verdict_too_early", {"request": {"actor": "Ops1", "verdict": "CONFIRMED"}, "http_result": r,
                                  "detail_state": get_detail(qa, ref).get("status")})

    # manual retest before rollback: must be refused.
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/retest",
             {"reason": "F5 negative: manual retest before successful revoke"}, timeout=60)
    step("25_retest_before_rollback", {"request": {"actor": "Ops1"}, "http_result": r,
                                       "rollback_status": get_detail(qa, ref).get("rollback_status")})

    # wait for observation-2 locked start, then advance to dispatch/poll it.
    s2 = datetime.fromisoformat(cycles[1]["starts_at"].replace("Z", "+00:00"))
    wait = (s2 - datetime.now(timezone.utc)).total_seconds() + 2.0
    if wait > 0:
        print(f"waiting {wait:.1f}s for observation-2 window start", flush=True)
        time.sleep(wait)
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/advance",
             {"reason": "F5 local mechanism dispatch observation-2"}, timeout=240)
    gv_obs2 = gv(r)
    obs2 = gv_obs2.get("observations") or []
    next_legal2 = cycles[-1]["ends_at"] if not (gv_obs2.get("state") == "ARCHIVED") else None
    step("26_advance_obs2", {"http_result": r, "state": gv_obs2.get("state"), "status": gv_obs2.get("status"),
                             "observations": obs2, "cycles": gv_obs2.get("cycles"),
                             "next_legal_advance_at": next_legal2,
                             "retest_ledger": retest_ledger_rows()})

    # wait for last locked cycle end, then advance to auto evaluate/archive.
    e2 = datetime.fromisoformat(cycles[-1]["ends_at"].replace("Z", "+00:00"))
    wait = (e2 - datetime.now(timezone.utc)).total_seconds() + 2.0
    if wait > 0:
        print(f"waiting {wait:.1f}s for observation-2 window end", flush=True)
        time.sleep(wait)
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/advance",
             {"reason": "F5 local mechanism final scheduler tick"}, timeout=240)
    gv_arch = gv(r)
    detail_arch = get_detail(qa, ref)
    archive_api = call(qa, "GET", "/api/v1/evolution/archive", timeout=60)
    step("27_advance_archived", {"http_result": r, "state": gv_arch.get("state"), "status": gv_arch.get("status"),
                                 "archive": gv_arch.get("archive"), "observations": gv_arch.get("observations"),
                                 "proposal_status": detail_arch.get("status"),
                                 "rollback_status": detail_arch.get("rollback_status"),
                                 "target_sha": target_state()["sha256"]})
    step("28_archive_api_after_archive", archive_api)
    save("29_db_snapshot_after_archive", snapshot_db("after_archive.sqlite"))
    step("30_after_archive_readback", {"proposal": {k: detail_arch.get(k) for k in (
        "chg_id", "title", "status", "rollback_status", "retest_state", "gain_verification",
        "verification_progress", "actions")}, "archive_rows": archive_rows(),
        "target": target_state(), "counts": db_counts()})

    # duplicate advance / start after archive: archived summary, no new tasks/archives.
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/advance",
             {"reason": "F5 duplicate advance after archive"}, timeout=120)
    d_dup_adv = get_detail(qa, ref)
    step("31_duplicate_advance_after_archive", {"http_result": r, "state": gv(r).get("state"), "status": gv(r).get("status"),
                                                "archive": gv(r).get("archive"), "counts": db_counts(),
                                                "retest_requests": len(retest_ledger_rows())})
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/start",
             {"reason": "F5 duplicate start after archive"}, timeout=120)
    step("32_duplicate_start_after_archive", {"http_result": r, "state": gv(r).get("state"), "status": gv(r).get("status"),
                                              "archive": gv(r).get("archive"), "counts": db_counts(),
                                              "retest_requests": len(retest_ledger_rows())})

    # Collect real observation evidence (ledger + per-request report stores + RUN json).
    obs_evidence = {"captured_at": now_iso(), "retest_ledger": retest_ledger_rows(),
                    "requests": []}
    req_root = RT / "retests" / "requests"
    if req_root.is_dir():
        for d in sorted(req_root.iterdir()):
            if not d.is_dir():
                continue
            rec = {"dir": d.name, "report_store": None, "run_json": None}
            rs = d / "report_store.db"
            if rs.is_file():
                con = _readonly_conn(rs)
                try:
                    tasks = con.execute("select count(*) from eval_tasks").fetchone()[0]
                    batches = con.execute("select count(*) from eval_batches").fetchone()[0]
                    rec["report_store"] = {"path": str(rs), "sha256": sha256_file(rs), "eval_tasks": tasks, "eval_batches": batches}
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
                    "path": str(runs[0]), "sha256": sha256_file(runs[0]), "run_id": rj.get("run_id"),
                    "formal": rj.get("formal"), "n": rj.get("n"), "counts": rj.get("counts"),
                    "versions": rj.get("versions"), "system": rj.get("system"),
                    "recall_multi_hop": {k: m.get(k) for k in ("value", "status", "sample", "qualification", "record_kind")} if m else None,
                }
            log = d / "runner.log"
            if log.is_file():
                rec["runner_log"] = log.read_text(encoding="utf-8", errors="replace")[:1200]
            obs_evidence["requests"].append(rec)
    step("33_observation_evidence", obs_evidence)
    save("33b_db_snapshot_with_archive", snapshot_db("with_archive.sqlite"))

    # 4) Ops1 revoke: real rollback + automatic separate recovery retest/archive.
    pre_revoke_sha = target_state()["sha256"]
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/revoke",
             {"reason": REVOKE_REASON}, timeout=300)
    d_rev = get_detail(qa, ref)
    restored_sha = target_state()["sha256"]
    step("34_revoke_ops1", {"request": {"actor": "Ops1", "reason": REVOKE_REASON}, "http_result": r,
                            "target_sha_before": pre_revoke_sha, "target_sha_after": restored_sha,
                            "status": d_rev.get("status"), "rollback_status": d_rev.get("rollback_status"),
                            "retest_state": d_rev.get("retest_state"), "retest": d_rev.get("retest"),
                            "rollback_result": d_rev.get("rollback_result"),
                            "target_restore": d_rev.get("retest", {}).get("target_restore") if isinstance(d_rev.get("retest"), dict) else None,
                            "counts": db_counts()})
    step("35_target_restored", target_state())
    step("36_ledger_after_rollback", {"operations": target_ledger_rows()})
    archive_after_rollback = call(qa, "GET", "/api/v1/evolution/archive", timeout=60)
    step("37_archive_api_after_rollback", archive_after_rollback)
    save("38_db_snapshot_after_rollback", snapshot_db("after_rollback.sqlite"))
    step("39_after_revoke_readback", {"proposal": {k: d_rev.get(k) for k in (
        "chg_id", "title", "status", "rollback_status", "retest_state", "retest", "rollback_recovery",
        "gain_verification", "verification_progress", "allowed_actions")},
        "archive_rows": archive_rows(), "target": target_state(), "counts": db_counts(),
        "retest_ledger": retest_ledger_rows()})

    # duplicate revoke replay: must not rollback/recover again.
    before_dup_counts = db_counts()
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/revoke",
             {"reason": REVOKE_REASON}, timeout=120)
    step("40_duplicate_revoke", {"request": {"actor": "Ops1", "reason": REVOKE_REASON, "replay": "exact"}, "http_result": r,
                                 "counts_before": before_dup_counts, "counts_after": db_counts(),
                                 "target_sha": target_state()["sha256"],
                                 "retest_requests": len(retest_ledger_rows()),
                                 "archive_rows": archive_rows()})

    # manual retest replay after rollback: returns existing recovery archive, no relaunch.
    r = call(ops, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/retest",
             {"reason": "F5 local mechanism manual retest replay after archived recovery"}, timeout=120)
    step("41_manual_retest_replay", {"http_result": r, "counts": db_counts(),
                                     "retest_requests": len(retest_ledger_rows()),
                                     "target_sha": target_state()["sha256"]})

    # advance after rollback must be refused (recovery retest isolated from gain observation).
    r = call(qa, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/verification/advance",
             {"reason": "F5 negative: advance gain observation after rollback"}, timeout=60)
    step("42_advance_after_rollback", {"http_result": r, "status": get_detail(qa, ref).get("status")})

    # archive filters & report center readback.
    filters = {}
    for q in ["", "?record_type=falsified_archive", "?record_type=rollback_recovery_archive",
              "?record_type=verification_record", "?record_type=gain_archive", "?benefit_status=falsified"]:
        key = q or "(all)"
        filters[key] = call(qa, "GET", "/api/v1/evolution/archive" + q, timeout=60)
    step("43_archive_filters", filters)
    reports = {"list": call(qa, "GET", "/api/v1/reports?limit=20", timeout=60),
               "summary": call(qa, "GET", "/api/v1/reports/summary", timeout=60),
               "runs": call(qa, "GET", "/api/v1/runs?limit=20", timeout=60),
               "loops": call(qa, "GET", "/api/v1/evolution/loops", timeout=60)}
    step("44_report_center", reports)

    # 5) restart formal server, verify cold readback from DB (WAL-safe backup + live API).
    pre_restart = {"at": now_iso(), "target": target_state(), "counts": db_counts(),
                   "archive": archive_rows(), "retest_requests": len(retest_ledger_rows()),
                   "proposal": {k: get_detail(qa, ref).get(k) for k in (
                       "chg_id", "title", "status", "rollback_status", "retest_state", "gain_verification")}}
    step("45_pre_restart_state", pre_restart)
    save("45b_db_snapshot_before_restart", snapshot_db("before_restart.sqlite"))
    restart = subprocess.run([sys.executable, str(F5 / "stack_ctl.py"), "restart-formal", "--mode", "new"],
                             capture_output=True, text=True, timeout=180)
    step("46_restart_command", {"returncode": restart.returncode, "stdout": restart.stdout[-1500:],
                                "stderr": restart.stderr[-1500:]})
    if restart.returncode != 0:
        raise SystemExit("formal restart failed")
    health = call(qa, "GET", "/api/v1/health", timeout=30)
    # old token is expected to be invalid after in-memory session loss
    old_token_status = health.get("http")
    qa2 = login("QA1")
    ops2 = login("Ops1")
    post_detail = get_detail(qa2, ref)
    archive_post = call(qa2, "GET", "/api/v1/evolution/archive", timeout=60)
    save("47_db_snapshot_after_restart", snapshot_db("after_restart.sqlite"))
    step("48_post_restart_readback", {"restart_health": call(qa2, "GET", "/api/v1/health", timeout=30),
                                      "proposal": {k: post_detail.get(k) for k in (
                                          "chg_id", "title", "status", "rollback_status", "retest_state",
                                          "gain_verification", "verification_progress")},
                                      "target": target_state(), "counts": db_counts(),
                                      "archive_rows": archive_rows(), "retest_requests": len(retest_ledger_rows()),
                                      "archive_api": archive_post})
    # duplicate callbacks after restart must still be idempotent and not relaunch retest.
    r = call(ops2, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/revoke",
             {"reason": REVOKE_REASON}, timeout=120)
    step("49_post_restart_duplicate_revoke", {"http_result": r, "counts": db_counts(),
                                              "retest_requests": len(retest_ledger_rows()),
                                              "target_sha": target_state()["sha256"]})
    r = call(ops2, "POST", f"/api/v1/change-requests/{requests.utils.quote(ref, safe='')}/retest",
             {"reason": "F5 local mechanism post-restart manual retest replay"}, timeout=120)
    step("50_post_restart_manual_retest", {"http_result": r, "counts": db_counts(),
                                           "retest_requests": len(retest_ledger_rows()),
                                           "archive_rows": archive_rows()})
    step("51_post_restart_archive_filters", {
        "falsified": call(qa2, "GET", "/api/v1/evolution/archive?record_type=falsified_archive", timeout=60),
        "rollback_recovery": call(qa2, "GET", "/api/v1/evolution/archive?record_type=rollback_recovery_archive", timeout=60),
    })
    step("52_post_restart_report_center", {"list": call(qa2, "GET", "/api/v1/reports?limit=20", timeout=60),
                                           "summary": call(qa2, "GET", "/api/v1/reports/summary", timeout=60)})

    # compact final summary
    final_detail = get_detail(qa2, ref)
    target_ops = target_ledger_rows()
    apply_op = next((o for o in target_ops if o.get("kind") == "apply" and o.get("proposal") == ref), {})
    proposal_run_id = re.sub(r"^PROP-(.*)-\d+$", r"\1", final_detail.get("title") or "")
    summary = {
        "schema": "f5.local-wiki-mechanism-flow.v1",
        "candidate_head": "4643aab536562e600d4fac765539c92eb463ee7a",
        "mode": {"formal": False, "allow_unreportable": True, "label": "local wiki mechanism mode; NOT FastGPT; NOT formal gain; local 90s observation windows are NOT official two-period periods"},
        "proposal_ref": ref, "proposal_title": final_detail.get("title"),
        "run_id": proposal_run_id,
        "target_before_sha256": json.loads((EVID / "10_pre_state.json").read_text(encoding="utf-8"))["target"]["sha256"],
        "target_after_apply_sha256": json.loads((EVID / "15_target_after_apply.json").read_text(encoding="utf-8"))["sha256"],
        "executor_version_digests": {"before": apply_op.get("before_version"), "after": apply_op.get("after_version")},
        "target_restored_sha256": target_state()["sha256"],
        "cycles": cycles,
        "next_legal_advance_observations": {
            "after_cycle1_pending": next_legal,
            "after_cycle2_pending": next_legal2,
        },
        "final_status": final_detail.get("status"),
        "final_rollback_status": final_detail.get("rollback_status"),
        "final_retest_state": final_detail.get("retest_state"),
        "final_gain_verification": final_detail.get("gain_verification"),
        "final_counts": db_counts(),
        "archive_rows": archive_rows(),
        "retest_ledger": retest_ledger_rows(),
        "target_ledger": target_ledger_rows(),
        "archive_api_final": call(qa2, "GET", "/api/v1/evolution/archive", timeout=60)["body"],
        "completed_at": now_iso(),
    }
    step("53_final_summary", summary)
    print("F5_MAIN_FLOW_DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
