"""F5 fresh end-to-end local mechanism reproduction driver.

WARNING: this runs real LLM calls (two or more local G3 runs), real local
probe/metric retests over ~3 minutes of observation windows, and writes only
inside the F5 workdir / copied local assets.  It never touches real DBs, port
8110 or remote services.  Requires key.env for the local forwarding gateway.

Usage (from the external F5 workdir, or set F5_WORKDIR):
  python run_all.py --fresh
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time

import requests

F5 = pathlib.Path(os.environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
PY = sys.executable
BASE = "http://127.0.0.1:28127"
EVID = F5 / "evidence"


def env() -> dict:
    e = dict(os.environ)
    e.update({"F5_WORKDIR": str(F5), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "NO_PROXY": "127.0.0.1,localhost"})
    return e


def run(script: str, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
    print("$", script, *args, flush=True)
    return subprocess.run([PY, str(F5 / script), *args], cwd=str(F5), env=env(), timeout=timeout,
                          capture_output=True, text=True)


def login() -> requests.Session:
    acc = {a["username"]: a["password"] for a in json.loads((F5 / "runtime_new" / "accounts.json").read_text(encoding="utf-8"))}
    s = requests.Session(); s.trust_env = False
    s.post(BASE + "/api/v1/auth/login", json={"username": "QA1", "password": acc["QA1"]}, timeout=30).raise_for_status()
    return s


def pending_details(s: requests.Session) -> list[dict]:
    items = s.get(BASE + "/api/v1/change-requests?limit=50", timeout=30).json()["data"]["items"]
    out = []
    for it in items:
        if it.get("status") == "pending":
            out.append(s.get(BASE + "/api/v1/change-requests/" + requests.utils.quote(it["chg_id"], safe=""), timeout=30).json()["data"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true", help="recreate assets/config/runtimes first")
    args = ap.parse_args()
    EVID.mkdir(parents=True, exist_ok=True)
    if args.fresh:
        r = run("prepare_runtime.py", "--fresh"); print(r.stdout[-800:], r.stderr[-800:], flush=True)
        if r.returncode != 0:
            return 1
        # port collision guard: local stack must not already be listening
        for port in (28090, 28123, 28127, 28220, 28482, 28490):
            import socket
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    print(f"PORT_IN_USE {port}; stop the old F5 stack first", flush=True)
                    return 2
    r = run("stack_ctl.py", "start", "--mode", "new"); print(r.stdout[-1200:], r.stderr[-800:], flush=True)
    if r.returncode != 0:
        return 1

    # Real G3 attempts until a proposal with a matching 'before' passes signing preflight.
    s = login()
    target = json.loads((F5 / "runtime_new" / "targets" / "wiki_retrieval_config.json").read_text(encoding="utf-8"))
    valid = None
    for attempt in range(1, 5):
        print(f"=== G3 attempt {attempt} ===", flush=True)
        rr = run("run_g3.py", f"_attempt{attempt}", timeout=300)
        print(rr.stdout[-1500:], rr.stderr[-800:], flush=True)
        if rr.returncode != 0:
            continue
        pending = pending_details(s)
        for d in pending:
            pre = d.get("signing_preflight") or {}
            if pre.get("supported") is True and (d.get("change") or {}).get("before") == target:
                valid = d
                break
        if valid is not None:
            print("valid proposal:", valid["title"], valid["chg_id"], flush=True)
            break
        # reject drifted proposals through the real business API (record evidence)
        for d in pending:
            rj = s.post(BASE + "/api/v1/change-requests/" + requests.utils.quote(d["chg_id"], safe="") + "/reject",
                        json={"reason": "F5 local: proposal before/after does not pass signing preflight (target drift); reject and regenerate from a fresh real G3 run."}, timeout=30)
            (EVID / f"03_drift_reject_attempt{attempt}.json").write_text(json.dumps(
                {"chg_id": d["chg_id"], "title": d["title"], "signing_preflight": d.get("signing_preflight"),
                 "reject_http": rj.status_code, "reject_body": rj.json()}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print("rejected drifted:", d["title"], rj.status_code, flush=True)
    if valid is None:
        print("NO_VALID_PROPOSAL after 4 G3 attempts", flush=True)
        return 3

    r = run("run_main_flow.py", timeout=900)
    print(r.stdout[-3000:], r.stderr[-1500:], flush=True)
    if r.returncode != 0:
        return 1
    r = run("collect_final_evidence.py", timeout=180)
    print(r.stdout[-1000:], r.stderr[-500:], flush=True)

    # Historical compatibility readback on the copied old DB.
    run("stack_ctl.py", "stop", "--only", "formal", timeout=60)
    time.sleep(2)
    r = run("stack_ctl.py", "start", "--mode", "compat", timeout=240)
    print(r.stdout[-1500:], r.stderr[-800:], flush=True)
    r = run("run_compat_readback.py", timeout=180)
    print(r.stdout[-1500:], r.stderr[-800:], flush=True)
    run("stack_ctl.py", "stop", timeout=60)
    print("F5_RUN_ALL_DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
