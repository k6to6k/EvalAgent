"""Run one real G3 five-stage run through the F5 local formal API and poll it."""
from __future__ import annotations

import json
import pathlib
import sys
import time

import requests

F5 = pathlib.Path(__import__("os").environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
RT = F5 / "runtime_new"
BASE = "http://127.0.0.1:28127"
EVID = F5 / "evidence"


def accounts() -> dict[str, str]:
    return {a["username"]: a["password"] for a in json.loads((RT / "accounts.json").read_text(encoding="utf-8"))}


def write(name: str, obj) -> None:
    EVID.mkdir(parents=True, exist_ok=True)
    (EVID / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else ""
    s = requests.Session()
    s.trust_env = False
    login = s.post(BASE + "/api/v1/auth/login", json={"username": "QA1", "password": accounts()["QA1"]}, timeout=30)
    login.raise_for_status()
    payload = {
        "adapter_id": "openkb-probe", "dataset_ids": ["QA-D3"], "level": "T2",
        "report_format": "markdown", "shared_run": "668a0062a83e4ceebeb9e8a48de4e6bc",
    }
    t0 = time.time()
    r = s.post(BASE + "/api/v1/runs", json=payload, timeout=60)
    body = r.json()
    write(f"01_g3_post{tag}.json", {"http": r.status_code, "request": payload, "body": body})
    if r.status_code not in (200, 201, 202):
        print("POST failed", r.status_code, r.text[:500])
        return 1
    run_id = (body.get("data") or {}).get("run_id") or (body.get("data") or {}).get("run_code")
    print("RUN", run_id, flush=True)
    last = None
    polls = []
    for i in range(80):
        time.sleep(3)
        d = s.get(BASE + "/api/v1/runs/" + requests.utils.quote(str(run_id), safe=""), timeout=30).json().get("data") or {}
        stage = (d.get("live_stage") or {}).get("name") or ""
        rec = {"poll": i + 1, "elapsed_s": round(time.time() - t0, 1), "status": d.get("status"), "stage": stage,
               "llm_call_count": d.get("llm_call_count")}
        polls.append(rec)
        print("POLL", rec, flush=True)
        last = d
        if d.get("status") in {"completed", "failed"}:
            break
    write(f"02_g3_run{tag}.json", {"payload": payload, "run_id": run_id, "elapsed_s": round(time.time() - t0, 1),
                                   "polls": polls, "detail": last})
    print(json.dumps({k: last.get(k) for k in ("status", "run_code", "error_message", "llm_call_count")},
                     ensure_ascii=False))
    return 0 if last and last.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
