"""F5 compatibility readback: current candidate 4643aab reads a copy of the
historical real local Wiki two-cycle mechanism DB (2026-12-22).  The original
old DB/target are never modified; only the copied runtime_compat DB is queried.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sqlite3
import time

import requests

F5 = pathlib.Path(__import__("os").environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
RT = F5 / "runtime_compat"
BASE = "http://127.0.0.1:28127"
EVID = F5 / "evidence"
_HERE = pathlib.Path(__file__).resolve()
_CAND_DEFAULT = _HERE.parents[3]
OLD_RT = pathlib.Path(os.environ.get("F5_OLD_RUNTIME") or (_CAND_DEFAULT.parent / "openkb-eval_src" / "_gain_mechanism_1222" / "runtime"))
OLD_DB = OLD_RT / "formal.sqlite"
OLD_TARGET = OLD_RT / "targets" / "wiki_retrieval_config.json"


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def save(name, obj):
    (EVID / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def call(s, method, path, body=None, timeout=120):
    t0 = time.time()
    r = s.request(method, BASE + path, json=body, timeout=timeout)
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        data = {"raw": r.text[:1000]}
    return {"http": r.status_code, "body": data, "elapsed_s": round(time.time() - t0, 2)}


def strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: strip_volatile(v) for k, v in obj.items() if k != "request_id"}
    if isinstance(obj, list):
        return [strip_volatile(v) for v in obj]
    return obj


def counts():
    con = sqlite3.connect("file:" + str(RT / "formal.sqlite").replace("\\", "/") + "?mode=ro", uri=True)
    try:
        out = {}
        for t in ("change_request", "change_approval", "proposal_lifecycle_event", "evolution_archive",
                  "rollback_recovery_archive", "report", "run"):
            try:
                out[t] = con.execute(f"select count(*) from {t}").fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                out[t] = f"ERR:{exc}"
        return out
    finally:
        con.close()


def main() -> int:
    original_before = {"old_db_sha256": sha(OLD_DB), "old_target_sha256": sha(OLD_TARGET)}
    acc = {a["username"]: a["password"] for a in json.loads((RT / "accounts.json").read_text(encoding="utf-8"))}
    s = requests.Session(); s.trust_env = False
    s.post(BASE + "/api/v1/auth/login", json={"username": "QA1", "password": acc["QA1"]}, timeout=30).raise_for_status()
    health = call(s, "GET", "/api/v1/health")
    items = call(s, "GET", "/api/v1/change-requests?limit=50")
    detail3 = None
    for it in (items["body"].get("data") or {}).get("items", []):
        if it.get("title") == "PROP-RUN-20261222-0004-01":
            detail3 = call(s, "GET", "/api/v1/change-requests/" + requests.utils.quote(it["chg_id"], safe=""))
            break
    if detail3 is None:
        raise SystemExit("historical proposal PROP-RUN-20261222-0004-01 not found in compat runtime")
    d3 = detail3["body"]["data"]
    archive1 = call(s, "GET", "/api/v1/evolution/archive")
    archive2 = call(s, "GET", "/api/v1/evolution/archive")  # repeated read
    falsified = call(s, "GET", "/api/v1/evolution/archive?record_type=falsified_archive")
    recovery = call(s, "GET", "/api/v1/evolution/archive?record_type=rollback_recovery_archive")
    reports = call(s, "GET", "/api/v1/reports?limit=20")
    report_summary = call(s, "GET", "/api/v1/reports/summary")
    before_adv = counts()
    adv = call(s, "POST", f"/api/v1/change-requests/{requests.utils.quote(d3['chg_id'], safe='')}/verification/advance",
               {"reason": "F5 compat: historical EXPIRED proposal idempotent advance readback"}, timeout=120)
    after_adv = counts()
    archive3 = call(s, "GET", "/api/v1/evolution/archive")
    original_after = {"old_db_sha256": sha(OLD_DB), "old_target_sha256": sha(OLD_TARGET)}

    out = {
        "schema": "f5.compat-readback.v1",
        "candidate_head": "4643aab536562e600d4fac765539c92eb463ee7a",
        "source_old_runtime": str(OLD_RT),
        "copied_runtime": str(RT),
        "old_db_snapshot_sha256": sha(RT / "formal.sqlite"),
        "health": health,
        "proposal_list": {"http": items["http"], "total": (items["body"].get("data") or {}).get("total"),
                          "titles": [(i.get("title"), i.get("status"), i.get("rollback_status"))
                                     for i in (items["body"].get("data") or {}).get("items", [])]},
        "historical_proposal": {k: d3.get(k) for k in (
            "chg_id", "title", "status", "rollback_status", "retest_state", "retest_error",
            "gain_verification", "verification_progress", "retest_state")},
        "archive_first": archive1, "archive_second": archive2, "archive_third_after_idempotent_advance": archive3,
        "archive_repeated_read_equal": (strip_volatile(archive1["body"]) == strip_volatile(archive2["body"]) == strip_volatile(archive3["body"])),
        "archive_repeated_read_equal_note": "compared after removing per-request request_id only",
        "archive_falsified_filter": {"http": falsified["http"], "items": len((falsified["body"].get("data") or {}).get("items", [])),
                                      "recovery": len((falsified["body"].get("data") or {}).get("rollback_recovery_archives", []))},
        "archive_recovery_filter": {"http": recovery["http"], "items": len((recovery["body"].get("data") or {}).get("items", [])),
                                     "recovery": len((recovery["body"].get("data") or {}).get("rollback_recovery_archives", []))},
        "report_center_list": reports,
        "report_center_summary": report_summary,
        "historical_advance_idempotent": {"http_result": adv, "counts_before": before_adv, "counts_after": after_adv},
        "compat_target": {"path": str(RT / "targets" / "wiki_retrieval_config.json"),
                          "sha256": sha(RT / "targets" / "wiki_retrieval_config.json"),
                          "content": json.loads((RT / "targets" / "wiki_retrieval_config.json").read_text(encoding="utf-8"))},
        "original_unchanged": {"before": original_before, "after": original_after,
                               "db_unchanged": original_before["old_db_sha256"] == original_after["old_db_sha256"],
                               "target_unchanged": original_before["old_target_sha256"] == original_after["old_target_sha256"]},
    }
    save("60_compat_readback.json", out)
    print("compat proposal:", d3.get("title"), d3.get("status"), d3.get("rollback_status"), d3.get("retest_state"))
    print("archive counts:", (archive1["body"].get("data") or {}).get("summary"))
    print("repeat equal:", out["archive_repeated_read_equal"], "advance http:", adv["http"], "counts equal:", before_adv == after_adv)
    print("old unchanged:", out["original_unchanged"]["db_unchanged"], out["original_unchanged"]["target_unchanged"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
