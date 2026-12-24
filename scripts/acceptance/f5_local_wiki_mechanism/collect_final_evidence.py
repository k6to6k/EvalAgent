"""Collect the final F5 local-mechanism DB extract and raw retest artifacts.

Read-only on the runtime; copies raw artifacts and a consistent DB snapshot to
f5/evidence.  Does not print secrets or SQL-write anything.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import shutil
import sqlite3

F5 = pathlib.Path(__import__("os").environ.get("F5_WORKDIR") or pathlib.Path(__file__).resolve().parent)
RT = F5 / "runtime_new"
EVID = F5 / "evidence"
DB = RT / "formal.sqlite"
RETESTS = RT / "retests"


def ro(path: pathlib.Path) -> sqlite3.Connection:
    con = sqlite3.connect("file:" + str(path).replace("\\", "/") + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def backup(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    con = ro(src)
    out = sqlite3.connect(dst)
    try:
        con.backup(out)
    finally:
        out.close(); con.close()


def main() -> int:
    dst = EVID / "db_snapshots" / "final_readback.sqlite"
    backup(DB, dst)

    raw_dir = EVID / "retests_raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)
    raw_dir.mkdir(parents=True)
    shutil.copy2(RETESTS / "retest_ledger.sqlite3", raw_dir / "retest_ledger.sqlite3")
    request_dirs = sorted((RETESTS / "requests").iterdir())
    ledger_con = ro(RETESTS / "retest_ledger.sqlite3")
    ledger = {}
    for row in ledger_con.execute("select * from retest_requests order by created_at"):
        d = dict(row)
        req = json.loads(d.pop("request_json"))
        d["cycle_id"] = (req.get("binding") or {}).get("cycle_id")
        ledger[d["task_id"]] = d
    ledger_con.close()

    requests_out = []
    for d in request_dirs:
        task_id = None
        runs = sorted((d / "runs").glob("RUN-*.json"))
        rj = json.loads(runs[0].read_text(encoding="utf-8")) if runs else {}
        # locate ledger row by directory prefix == task hash
        matches = [v for v in ledger.values() if d.name.startswith(str(v.get("task_id", "")).replace("RETEST-", ""))]
        task_id = matches[0]["task_id"] if matches else None
        rec = {"dir": d.name, "task_id": task_id, "cycle_id": matches[0]["cycle_id"] if matches else None,
               "batch_id": matches[0]["batch_id"] if matches else None,
               "status": matches[0]["status"] if matches else None,
               "attempts": matches[0]["attempts"] if matches else None,
               "report_store": None, "run": None}
        rs = d / "report_store.db"
        if rs.is_file():
            out = raw_dir / (task_id or d.name)
            out.mkdir(parents=True, exist_ok=True)
            for name in ("report_store.db", "runner.log", "runner_invocations.jsonl"):
                p = d / name
                if p.is_file():
                    shutil.copy2(p, out / name)
            for p in runs:
                shutil.copy2(p, out / p.name)
            con = ro(rs)
            try:
                rec["report_store"] = {
                    "sha256": sha(rs), "eval_tasks": con.execute("select count(*) from eval_tasks").fetchone()[0],
                    "eval_batches": con.execute("select count(*) from eval_batches").fetchone()[0],
                    "eval_batch_reports": con.execute("select count(*) from eval_batch_reports").fetchone()[0],
                    "eval_evidence": con.execute("select count(*) from eval_evidence").fetchone()[0],
                }
                b = con.execute("select batch_id,payload from eval_batches order by rowid desc limit 1").fetchone()
                if b:
                    payload = json.loads(b[1])
                    rec["report_store"].update({"batch_id": b[0], "scope": payload.get("scope"),
                                                 "batch_status": payload.get("status"),
                                                 "batches_results_count": len(payload.get("results") or [])})
            finally:
                con.close()
        if rj:
            m = next((x for x in rj.get("metrics", []) if x.get("metric_id") == "recall_multi_hop"), None)
            prov = (m or {}).get("provenance") or {}
            rec["run"] = {
                "run_local_id": rj.get("run_id"), "sha256": sha(runs[0]), "formal": rj.get("formal"),
                "n": rj.get("n"), "counts": rj.get("counts"), "versions": rj.get("versions"),
                "metric": {k: (m or {}).get(k) for k in ("value", "status", "sample", "qualification", "record_kind")},
                "datasets": (m or {}).get("datasets"),
                "provenance_subset": {k: prov.get(k) for k in (
                    "dataset_versions", "probe_version", "scoring_version", "registry_version",
                    "trigger_level", "system_version", "execution_profile")},
            }
        requests_out.append(rec)

    con = ro(dst)
    lifecycle = []
    for r in con.execute("select * from proposal_lifecycle_event where proposal_id=2 order by id"):
        item = dict(r)
        detail = con.execute("select detail_json from handoff_proposal_event_detail where event_id=?",
                             (r["id"],)).fetchone()
        if detail is None:
            detail = con.execute("select detail_json from handoff_proposal_event_detail where event_id=?",
                                 (r["event_code"],)).fetchone()
        if detail is not None:
            try:
                item["detail"] = json.loads(detail[0])
            except Exception:  # noqa: BLE001
                item["detail"] = detail[0]
        lifecycle.append(item)
    extract = {
        "schema": "f5.local-wiki-mechanism-db-extract.v1",
        "db_snapshot": str(dst), "db_snapshot_sha256": sha(dst),
        "proposal_lifecycle_events": lifecycle,
        "change_requests": [dict(r) for r in con.execute(
            "select id,chg_code,title,status,rollback_status,required_approvals,current_approvals,target_type,target_name,created_at from change_request order by id")],
        "change_approvals": [dict(r) for r in con.execute(
            "select change_request_id,approval_role,approver,approver_title,decision,note,decided_at from change_approval order by id")],
        "evolution_archive": [dict(r) for r in con.execute("select * from evolution_archive order by id")],
        "rollback_recovery_archive": [dict(r) for r in con.execute("select * from rollback_recovery_archive order by rowid")],
        "reports": [dict(r) for r in con.execute(
            "select report_code,report_type,title,period,run_id,verdict,status,created_at from report order by id")],
        "runs": [dict(r) for r in con.execute(
            "select id,run_code,status,trigger_mode,llm_call_count,started_at,finished_at from run order by id")],
        "retest_ledger": [dict(r) for r in ledger.values()],
        "retest_requests": requests_out,
        "target_operations": None,
    }
    con.close()
    ledger_db = RT / "targets" / "wiki_retrieval_config.json.operations.sqlite3"
    if ledger_db.is_file():
        outledger = EVID / "target_operations.sqlite3"
        backup(ledger_db, outledger)
        lc = ro(outledger)
        ops = []
        for r in lc.execute("select * from operation order by rowid"):
            d = dict(r)
            for k in ("receipt", "restore_json"):
                if isinstance(d.get(k), str):
                    try:
                        d[k + "_parsed"] = json.loads(d[k])
                    except Exception:  # noqa: BLE001
                        pass
            ops.append(d)
        lc.close()
        extract["target_operations"] = {"path": str(outledger), "sha256": sha(outledger),
                                        "ops": [{k: v for k, v in op.items() if k in (
                                            "kind", "proposal", "request", "binding", "before_version", "after_version",
                                            "receipt_parsed")} for op in ops]}
    (EVID / "54_final_db_extract.json").write_text(json.dumps(extract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Correct the earlier hardcoded summary field (conflated file hash with executor version digest).
    summary_path = EVID / "53_final_summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["target_after_apply_sha256"] = "d6afc6fe4db2a50cebbb3988a5d9c1b39ff9cf817c5dc1d70a99313dba89a213"
        summary["executor_version_digests"] = {
            "note": "target file SHA256 differs from executor config version digest",
            "before": "sha256:66fd36f8cb6523ee4e44f49127eb4710e36a3d7b3f460934dc0d1520ba424304",
            "after": "sha256:a02f55bb4388da0918eebfa45c79cf0bd521f48f23514c8009e1951783cf7028",
        }
        summary["summary_correction"] = "2026-12-24T22:20+08:00: target_after_apply_sha256 corrected from executor digest a02f55bb... to actual file SHA256 d6afc6fe...; see 15_target_after_apply.json and 54_final_db_extract.json"
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("WROTE", EVID / "54_final_db_extract.json")
    print("lifecycle events:", len(lifecycle), "approvals:", len(extract["change_approvals"]), "requests:", len(requests_out))
    for r in requests_out:
        print(" ", r["cycle_id"], r["task_id"], r["batch_id"], "run_local=", (r["run"] or {}).get("run_local_id"),
              "system_version=", (r["run"] or {}).get("provenance_subset", {}).get("system_version"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
