"""F5 negative check: drifted proposal (before mismatch) is blocked at sign preflight, then rejected."""
from __future__ import annotations

import json
import pathlib
import requests

F5 = pathlib.Path(__import__("os").environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
RT = F5 / "runtime_new"
BASE = "http://127.0.0.1:28127"
EVID = F5 / "evidence"


def save(name, obj):
    (EVID / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    acc = {a["username"]: a["password"] for a in json.loads((RT / "accounts.json").read_text(encoding="utf-8"))}
    s = requests.Session(); s.trust_env = False
    s.post(BASE + "/api/v1/auth/login", json={"username": "QA1", "password": acc["QA1"]}, timeout=30).raise_for_status()
    items = s.get(BASE + "/api/v1/change-requests", timeout=30).json()["data"]["items"]
    pending = [i for i in items if i.get("status") == "pending"]
    if not pending:
        print("no pending proposal")
        return 1
    ref = pending[-1]["chg_id"]
    before = s.get(BASE + "/api/v1/change-requests/" + requests.utils.quote(ref, safe=""), timeout=30).json()["data"]
    save("03_drift_before.json", before)
    pre = before.get("signing_preflight") or {}
    print("proposal", before.get("title"), "preflight supported", pre.get("supported"), "codes", pre.get("codes"))
    print("allowed_actions", before.get("allowed_actions"))
    # 1) Drifted proposal: real approve attempt must be blocked.
    r = s.post(BASE + "/api/v1/change-requests/" + requests.utils.quote(ref, safe="") + "/approve",
               json={"note": "F5 local drift check: QA1 approval attempt"}, timeout=30)
    save("04_drift_approve_blocked.json", {"request": {"note": "F5 local drift check: QA1 approval attempt"},
                                          "http": r.status_code, "body": r.json()})
    print("approve", r.status_code, r.text[:280])
    # 2) Reject the drifted proposal with an explicit reason (legitimate business action).
    r2 = s.post(BASE + "/api/v1/change-requests/" + requests.utils.quote(ref, safe="") + "/reject",
                json={"reason": "F5 local: proposal before.retrieve_top_k=10 inferred from EV-05 differs from the actual isolated target wiki_retrieval_config.json (retrieve_top_k=5); preflight blocks signing as drift. Reject this drifted proposal and generate a new one from a fresh real G3 run."},
                timeout=30)
    try:
        body2 = r2.json()
    except Exception:  # noqa: BLE001
        body2 = {"raw": r2.text[:1000]}
    save("05_drift_reject.json", {"http": r2.status_code, "body": body2})
    print("reject", r2.status_code, r2.text[:280])
    after = s.get(BASE + "/api/v1/change-requests/" + requests.utils.quote(ref, safe=""), timeout=30).json()["data"]
    save("06_drift_after.json", after)
    print("after status", after.get("status"), "reject_reason", str(after.get("reject_reason"))[:120])
    return 0 if r.status_code == 409 and r2.status_code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
