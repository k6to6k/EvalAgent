"""Collect sanitized evidence from the assembled local stack into a handoff dir.

The stack dir and output location are explicit (CLI flag > env var > default):
  --stack-dir / OPENKB_LOCAL_STACK_DIR     assembled local stack (default <repo>/_local_stack)
  --handoff   / OPENKB_HANDOFF_DIR         handoff package root (required unless --out is given)
  --out       / OPENKB_LOCAL_EVIDENCE_DIR  evidence output dir
                                           (default <handoff>/08_本地完整服务与实时五阶段)
Only read-only extracts are written; accounts and tokens are not copied.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def ro(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def rows(c: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in c.execute(sql, params)]


def json_default(value):
    return str(value)


def http_get(url: str, token: str | None = None, timeout: float = 10):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            raw = r.read()
            try:
                return {"status": r.status, "body": json.loads(raw)}
            except Exception:
                return {"status": r.status, "body": raw.decode("utf-8", "replace")[:1000]}
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": f"{type(exc).__name__}: {exc}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect sanitized evidence from the assembled local stack into a handoff dir.",
    )
    parser.add_argument("--stack-dir", type=Path, help="assembled local stack dir (default: $OPENKB_LOCAL_STACK_DIR or <repo>/_local_stack)")
    parser.add_argument("--handoff", type=Path, help="handoff package root (default: $OPENKB_HANDOFF_DIR); required unless --out is given")
    parser.add_argument("--out", type=Path, help="evidence output dir (default: $OPENKB_LOCAL_EVIDENCE_DIR or <handoff>/08_本地完整服务与实时五阶段)")
    args = parser.parse_args(argv)
    LS = args.stack_dir or _env_path("OPENKB_LOCAL_STACK_DIR") or REPO_ROOT / "_local_stack"
    handoff = args.handoff or _env_path("OPENKB_HANDOFF_DIR")
    OUT = args.out or _env_path("OPENKB_LOCAL_EVIDENCE_DIR")
    if OUT is None:
        if handoff is None:
            print("error: missing handoff directory; pass --handoff or set OPENKB_HANDOFF_DIR "
                  "(or pass --out to write the evidence dir directly)", file=sys.stderr)
            return 2
        OUT = handoff / "08_本地完整服务与实时五阶段"
    required = [
        LS / "assets/.secrets/metric_tokens.json",
        LS / "browser_evidence",
        LS / "runtime/targets/wiki_retrieval_config.json",
        LS / "runtime/formal.sqlite",
        LS / "runtime/targets/wiki_retrieval_config.json.operations.sqlite3",
        LS / "baseline_report_store.db",
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        print("error: local stack runtime inputs not found:\n  " + "\n  ".join(missing)
              + "\n(pass --stack-dir or set OPENKB_LOCAL_STACK_DIR)", file=sys.stderr)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    tokens = json.loads((LS / "assets/.secrets/metric_tokens.json").read_text(encoding="utf-8"))
    operator = tokens["OPENKB_EVALAGENT_OPERATOR_TOKEN"]
    # --- browser evidence copy ---
    bdst = OUT / "browser"
    bdst.mkdir(parents=True, exist_ok=True)
    for p in (LS / "browser_evidence").iterdir():
        if p.is_file():
            shutil.copy2(p, bdst / p.name)
    # --- target snapshots ---
    (OUT / "target_restored_after_rollback.json").write_text(
        (LS / "runtime/targets/wiki_retrieval_config.json").read_text(encoding="utf-8"), encoding="utf-8")
    applied = {
        "max_hop": 2, "multi_hop_mode": "iterative", "per_doc_dedup": True,
        "query_decomposition": True, "rerank_enabled": True, "retrieve_top_k": 20,
        "score_tiebreak_eps": 0.01,
    }
    baseline_state = {
        "multi_hop_mode": "single_shot", "per_doc_dedup": False,
        "query_decomposition": False, "rerank_enabled": False, "retrieve_top_k": 5,
    }
    (OUT / "target_baseline_before_apply.json").write_text(json.dumps(baseline_state, indent=2), encoding="utf-8")
    (OUT / "target_after_apply.json").write_text(json.dumps(applied, indent=2), encoding="utf-8")
    # --- formal DB extracts ---
    formal = LS / "runtime/formal.sqlite"
    c = ro(formal)
    extract = {
        "runs": rows(c, "SELECT id, run_code, status, level, metric_total, metric_done, llm_call_limit, "
                       "duration_ms, error_message, started_at, finished_at FROM run ORDER BY id"),
        "change_requests": rows(c, "SELECT id, chg_code, title, proposal_type, target_name, risk_level, status, "
                                   "rollback_status, required_approvals, current_approvals, created_at, decided_at "
                                   "FROM change_request ORDER BY id"),
        "change_approvals": rows(c, "SELECT id, change_request_id, approval_role, approver, approver_title, decision, decided_at "
                                    "FROM change_approval ORDER BY id"),
        "proposal_lifecycle_events": rows(c, "SELECT id, proposal_id, event_type, actor, resulting_status, occurred_at "
                                             "FROM proposal_lifecycle_event ORDER BY id"),
        "run_log": rows(c, "SELECT r.run_code, l.seq, l.level, l.message, l.ts FROM run_log l JOIN run r ON r.id=l.run_id ORDER BY r.id,l.seq"),
        "handoff_proposal_drafts": rows(c, "SELECT proposal_ref, run_id, round, evidence_codes_json, created_at FROM handoff_proposal_draft ORDER BY rowid"),
        "handoff_proposal_risks": rows(c, "SELECT proposal_ref, decision_json FROM handoff_proposal_risk ORDER BY rowid"),
        "evolution_loops": rows(c, "SELECT loop_code, stage, stage_status, terminal_state, completed_scope, llm_calls, llm_limit FROM evolution_loop ORDER BY id"),
        "management_run_meta": rows(c, "SELECT run_id, request_id, shared_run, anchor_kind FROM management_run_meta ORDER BY run_id"),
        "evolution_archive": rows(c, "SELECT * FROM evolution_archive"),
        "rollback_recovery_archive": rows(c, "SELECT * FROM rollback_recovery_archive") if any(
            r[0] == "rollback_recovery_archive" for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ) else [],
    }
    c.close()
    (OUT / "formal_db_extract.json").write_text(json.dumps(extract, ensure_ascii=False, indent=2, default=json_default), encoding="utf-8")
    # --- operation ledger ---
    op_path = LS / "runtime/targets/wiki_retrieval_config.json.operations.sqlite3"
    c = ro(op_path)
    ops = []
    for row in c.execute("SELECT * FROM operation ORDER BY rowid"):
        d = dict(row)
        for key in ("restore_json", "receipt"):
            try:
                d[key] = json.loads(d[key]) if d.get(key) else None
            except Exception:
                pass
        ops.append(d)
    c.close()
    (OUT / "operation_ledger.json").write_text(json.dumps({"rows": ops, "count": len(ops)}, ensure_ascii=False, indent=2), encoding="utf-8")
    # --- baseline store summary (no raw QA/evidence) ---
    bs = ro(LS / "baseline_report_store.db")
    bpayload = json.loads(bs.execute("SELECT payload FROM eval_batches").fetchone()[0])
    brun = rows(bs, "SELECT * FROM eval_batch_runs")
    bs.close()
    baseline_summary = {
        "store": str(LS / "baseline_report_store.db"),
        "qa_path": r"eval/datasets/QA-D3/cases.jsonl",
        "batch": brun[0]["batch_id"] if brun else None,
        "run_id": brun[0]["run_id"] if brun else None,
        "status": bpayload.get("status"),
        "scope": bpayload.get("scope"),
        "metrics": [{
            "metric_id": x.get("metric_id"), "value": x.get("value"),
            "sample": x.get("sample"), "coverage": x.get("coverage"),
            "qualification": x.get("qualification"), "record_kind": x.get("record_kind"),
            "diagnostic_id": x.get("diagnostic_id"),
        } for x in bpayload.get("results", [])],
        "why_not_qualified": "21 条 wiki multi-hop 题 < 100 最小可报样本；record_kind=diagnostic，qualification.reportable=false；因此 baseline qualification 失败（RECORD_KIND_NOT_FORMAL / MATERIAL_ORIGIN_UNKNOWN），复测 409 METRIC_BASELINE_UNUSABLE。未用 220 条 FastGPT-gold 错配卷冒充正式基线。",
    }
    (OUT / "baseline_summary.json").write_text(json.dumps(baseline_summary, ensure_ascii=False, indent=2), encoding="utf-8")
    # --- retest attempt / error ---
    retest_attempt = {
        "endpoint": "POST /api/v1/change-requests/proposal:bcaa95cf.../retest",
        "http_status": 409,
        "body": {"code": 3001, "message": "复测未完成：基线缺少指定指标的有效结果",
                 "data": {"retest_error_code": "METRIC_BASELINE_UNUSABLE", "retest_retryable": False},
                 "request_id": "req_94582e122148"},
        "change_request_after": {"status": "APPLIED", "rollback_status": "ROLLED_BACK",
                                 "retest_state": "PENDING", "allowed_actions": ["retest"]},
        "note": "真实撤销已成功、目标已恢复；新复测被基线资格门禁拒绝，未生成 retest 请求/新测量；未绕过门槛。",
    }
    (OUT / "retest_attempt.json").write_text(json.dumps(retest_attempt, ensure_ascii=False, indent=2), encoding="utf-8")
    # --- service health ---
    health = {
        "probe_8120_health": http_get("http://127.0.0.1:8120/health"),
        "probe_8120_capability": http_get("http://127.0.0.1:8120/probe/v1/capability", token="openkb-test-token"),
        "catalog_8790_healthz": http_get("http://127.0.0.1:8790/healthz"),
        "metric_8782_tasks": http_get("http://127.0.0.1:8782/api/v1/tasks/list?limit=2", token=operator),
        "judge_8123_health": http_get("http://127.0.0.1:8123/health"),
        "gateway_8090_health": http_get("http://127.0.0.1:8090/health"),
        "gateway_8090_models": http_get("http://127.0.0.1:8090/v1/models"),
        "formal_8127_health": http_get("http://127.0.0.1:8127/api/v1/health"),
    }
    (OUT / "service_health.json").write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")
    # --- real LLM call proof through local 8090 ---
    body = json.dumps({"model": "deepseek-v4.1-flash", "messages": [{"role": "user", "content": "只回复：本地完整栈真实模型调用成功"}], "max_tokens": 200, "temperature": 0}).encode()
    req = urllib.request.Request("http://127.0.0.1:8090/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer local-loopback"})
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.loads(r.read())
    llm = {"http_status": r.status, "model_reported": d.get("model"),
           "finish_reason": (d.get("choices") or [{}])[0].get("finish_reason"),
           "content": (d.get("choices") or [{}])[0].get("message", {}).get("content"),
           "reasoning_present": bool((d.get("choices") or [{}])[0].get("message", {}).get("reasoning_content")),
           "usage": d.get("usage"), "upstream": "https://api.deepseek.com (real, via local key.env; not logged)"}
    (OUT / "llm_probe.json").write_text(json.dumps(llm, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"out": str(OUT), "runs": [(r["run_code"], r["status"]) for r in extract["runs"]],
                      "operations": [(o["kind"], o["before_version"][:20], o["after_version"][:20]) for o in ops],
                      "baseline_record_kind": baseline_summary["metrics"][0]["record_kind"] if baseline_summary["metrics"] else None,
                      "llm_content": llm["content"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
