"""Independent evidence/governance audit used by the new verifier and anti-examples.

Key principle: expected sets are rebuilt from *independent raw records* (the
question batch + the batch's own raw evidence list + governance facts), never
from a fixed historical count such as 221.  Deleting rows, duplicating or
replacing rows, changing the QA batch, or pointing at another RUN/batch must
therefore fail for a business reason.

Two layers are reported separately:
* structural integrity (evidence/case/request/digest/scoring/batch/RUN and
  approval facts / physical writes / rollback / retest / archive references);
* formal comparability (gold identifiers must actually exist in the target
  corpus namespace).  The historical Wiki retest sample is structurally sound
  but **not** formally comparable: its 220-item QA gold document IDs intersect
  the returned Wiki doc IDs in 0 places.  That is reported as an explicit
  warning and ``formal_benefit_valid=False``; it must never be sold as a valid
  gain/recovery conclusion.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Mapping


def _json(text: Any, default: Any = None) -> Any:
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _ro(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_qa(path: str | Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        rows[str(item.get("case_id"))] = item
    return rows


# ---------------------------------------------------------------------------
# Retest report-store evidence audit
# ---------------------------------------------------------------------------


def audit_retest_store(
    store_path: str | Path,
    *,
    qa_path: str | Path,
    expected_run_id: str | None = None,
    expected_scope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    store = Path(store_path)
    failures: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {"store": str(store), "batches": []}
    if not store.is_file():
        return {"ok": False, "failures": ["STORE_MISSING: 报告库不存在"], "warnings": [],
                "formal_benefit_valid": False, "details": details}
    qa = load_qa(qa_path)
    expected_cases = set(qa)
    details["qa"] = {
        "path": str(qa_path), "sha256": _sha_file(Path(qa_path)),
        "cases": len(qa), "distinct_case_ids": len(expected_cases),
    }
    if not qa:
        failures.append("QA_EMPTY: 题卷没有任何 case_id")
    conn = _ro(store)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "eval_evidence" not in tables or "eval_batches" not in tables:
            return {"ok": False, "failures": ["STORE_SCHEMA_INVALID: 缺少 eval_batches/eval_evidence"],
                    "warnings": [], "formal_benefit_valid": False, "details": details}
        batches = conn.execute("SELECT batch_id, task_id, payload FROM eval_batches ORDER BY rowid").fetchall()
        if not batches:
            failures.append("BATCH_MISSING: 报告库没有批次")
        evidence_rows = conn.execute("SELECT evidence_id, payload FROM eval_evidence").fetchall()
        row_map: dict[str, dict[str, Any]] = {}
        duplicate_row_ids: list[str] = []
        for row in evidence_rows:
            eid = str(row["evidence_id"])
            if eid in row_map:
                duplicate_row_ids.append(eid)
            payload = _json(row["payload"])
            if not isinstance(payload, dict):
                failures.append(f"EVIDENCE_ROW_INVALID_JSON: {eid}")
                continue
            row_map[eid] = payload
        if duplicate_row_ids:
            failures.append(f"EVIDENCE_DUPLICATE_ROW: {sorted(set(duplicate_row_ids))[:3]}")

        for batch in batches:
            batch_id = str(batch["batch_id"])
            payload = _json(batch["payload"], {})
            entry: dict[str, Any] = {"batch_id": batch_id, "task_id": str(batch["task_id"])}
            bfail: list[str] = []
            if not isinstance(payload, dict):
                bfail.append("BATCH_PAYLOAD_INVALID")
                payload = {}
            if str(payload.get("batch_id")) != batch_id:
                bfail.append(f"BATCH_ID_MISMATCH: payload={payload.get('batch_id')} table={batch_id}")
            if str(payload.get("status")) not in ("completed", "partial"):
                bfail.append(f"BATCH_NOT_TERMINAL: {payload.get('status')}")
            results = payload.get("results") if isinstance(payload.get("results"), list) else []
            ev_list = payload.get("evidence") if isinstance(payload.get("evidence"), list) else []
            entry["results"] = len(results)
            entry["payload_evidence"] = len(ev_list)
            if not results:
                bfail.append("RESULT_MISSING: 批次没有指标结果")
            # Raw expected evidence set comes from the batch's own raw list;
            # count comes from raw list, never a fixed historical number.
            payload_ids = [str(item.get("evidence_id")) for item in ev_list if isinstance(item, dict)]
            if len(payload_ids) != len(set(payload_ids)):
                bfail.append("BATCH_EVIDENCE_ID_DUPLICATE: 批次原始 evidence 列表存在重复 ID")
            for eid in payload_ids:
                if eid not in row_map:
                    bfail.append(f"EVIDENCE_MISSING_ROW: {eid}")
                    continue
                raw_entry = next(item for item in ev_list if str(item.get("evidence_id")) == eid)
                if raw_entry != row_map[eid]:
                    bfail.append(f"EVIDENCE_PAYLOAD_REPLACED: {eid} 与批次原始记录不一致")
            # Any table row not referenced by this batch's raw list is extra.
            extra_ids = sorted(set(row_map) - set(payload_ids))
            if extra_ids:
                bfail.append(f"EVIDENCE_EXTRA_ROWS: {len(extra_ids)} 条表内证据不在批次原始列表：{extra_ids[:2]}")
            entry["table_evidence"] = len(row_map)
            if len(row_map) != len(payload_ids):
                bfail.append(f"EVIDENCE_COUNT_MISMATCH: table={len(row_map)} raw={len(payload_ids)}")
            # RUN / batch mapping.
            run_rows = conn.execute(
                "SELECT run_id FROM eval_batch_runs WHERE batch_id = ?", (batch_id,)
            ).fetchall()
            run_ids = [str(row[0]) for row in run_rows]
            entry["run_ids"] = run_ids
            if len(run_ids) != 1:
                bfail.append(f"BATCH_RUN_MAPPING_INVALID: run_ids={run_ids}")
            if expected_run_id and run_ids != [expected_run_id]:
                bfail.append(f"WRONG_RUN: batch {batch_id} -> {run_ids}, expected [{expected_run_id}]")
            scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
            target = str(scope.get("tested_system") or "")
            adapter = str(scope.get("adapter_id") or "")
            track = str(scope.get("track") or "")
            entry.update({"target": target, "adapter": adapter, "track": track})
            if expected_scope:
                for key, got in (("target_id", target), ("adapter_id", adapter), ("track", track)):
                    want = expected_scope.get(key)
                    if want is not None and got != str(want):
                        bfail.append(f"SCOPE_MISMATCH: {key}={got!r}, expected {want!r}")
            # Classify evidence.
            retrieve: dict[str, dict[str, Any]] = {}
            scoring: list[dict[str, Any]] = []
            other_probes: list[str] = []
            for raw_item in ev_list:
                eid = str(raw_item.get("evidence_id"))
                probe = str(raw_item.get("probe") or "")
                cid = str(raw_item.get("case_id") or "")
                if probe == "retrieve":
                    if cid in retrieve:
                        bfail.append(f"RETRIEVE_DUPLICATE_CASE: {cid}")
                    retrieve[cid] = raw_item
                elif probe == "scoring":
                    scoring.append(raw_item)
                else:
                    other_probes.append(probe)
            entry.update({"retrieve": len(retrieve), "scoring": len(scoring),
                          "other_probes": sorted(set(other_probes))})
            if set(retrieve) != expected_cases:
                missing = sorted(expected_cases - set(retrieve))
                extra = sorted(set(retrieve) - expected_cases)
                bfail.append(
                    f"CASE_SET_MISMATCH: 题卷 {len(expected_cases)} / 检索证据 {len(retrieve)}；"
                    f"缺 {missing[:3]}；多 {extra[:3]}"
                )
            if len(scoring) != len(results):
                bfail.append(f"SCORING_EVIDENCE_COUNT: {len(scoring)} != 指标数 {len(results)}")
            # Per-metric scoring recomputation from raw retrieve chunks + QA gold.
            result_by_metric = {
                str(row.get("metric_id")): row for row in results if isinstance(row, dict)
            }
            scoring_by_metric: dict[str, dict[str, Any]] = {}
            for item in scoring:
                meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                metric = str(meta.get("metric_id") or "")
                if metric:
                    scoring_by_metric[metric] = item
            gold_docs = {x for row in qa.values() for x in (row.get("gold_doc_ids") or [])}
            returned_docs: set[str] = set()
            entry["metrics"] = []
            for metric, result in result_by_metric.items():
                mfail: list[str] = []
                item = scoring_by_metric.get(metric)
                meta = item.get("metadata") if item and isinstance(item.get("metadata"), dict) else {}
                cases = meta.get("cases") if isinstance(meta.get("cases"), list) else []
                cids = [str(case.get("case_id") or "") for case in cases if isinstance(case, dict)]
                if len(cases) != len(expected_cases) or set(cids) != expected_cases or len(set(cids)) != len(cids):
                    mfail.append(f"SCORING_CASE_SET_MISMATCH: cases={len(cases)} qa={len(expected_cases)}")
                sample = result.get("sample") if isinstance(result.get("sample"), dict) else {}
                coverage = result.get("coverage") if isinstance(result.get("coverage"), dict) else {}
                n = len(expected_cases)
                if sample.get("valid_count") != n or sample.get("total_count") != n:
                    mfail.append(f"SAMPLE_COUNT_MISMATCH: valid={sample.get('valid_count')} total={sample.get('total_count')} qa={n}")
                if coverage.get("complete") is not True or coverage.get("counted_count") != n:
                    mfail.append("COVERAGE_INCOMPLETE: coverage.complete/counted_count 与题卷不符")
                values: list[float] = []
                for case in cases:
                    if not isinstance(case, dict):
                        continue
                    cid = str(case.get("case_id") or "")
                    qa_row = qa.get(cid)
                    if qa_row is None:
                        continue
                    raw = retrieve.get(cid, {})
                    meta_retr = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
                    response = meta_retr.get("response") if isinstance(meta_retr.get("response"), dict) else {}
                    chunks = response.get("chunks") if isinstance(response.get("chunks"), list) else []
                    k = int(case.get("k") or qa_row.get("evaluation_k") or 5)
                    docs_top = {str(c.get("doc_id")) for c in chunks[:k] if isinstance(c, dict)}
                    returned_docs.update(str(c.get("doc_id")) for c in chunks if isinstance(c, dict))
                    golds = {str(x) for x in (qa_row.get("gold_doc_ids") or [])}
                    expected_value = (len(golds & docs_top) / len(golds)) if golds else 0.0
                    try:
                        value = float(case.get("value"))
                    except (TypeError, ValueError):
                        mfail.append(f"SCORING_VALUE_INVALID: {cid}")
                        continue
                    if not math.isclose(value, expected_value, rel_tol=0.0, abs_tol=1e-9):
                        mfail.append(f"CASE_HIT_MISMATCH: {cid} scoring={value} rebuilt={expected_value}")
                    values.append(value)
                rebuilt = (sum(values) / len(values)) if values else float("nan")
                try:
                    stored = float(result.get("value"))
                except (TypeError, ValueError):
                    mfail.append("RESULT_VALUE_INVALID")
                    stored = float("nan")
                if not math.isclose(rebuilt, stored, rel_tol=0.0, abs_tol=1e-9):
                    mfail.append(f"METRIC_RECOMPUTE_MISMATCH: {metric} rebuilt={rebuilt} stored={stored}")
                if result.get("diagnostic_id") is not None or result.get("record_kind") != "formal":
                    mfail.append("RESULT_NOT_FORMAL: 诊断/非正式记录不能作为复测依据")
                entry["metrics"].append({
                    "metric": metric, "stored": stored, "rebuilt": rebuilt,
                    "n": n, "k": (cases[0].get("k") if cases else None),
                    "ok": not mfail, "failures": mfail,
                })
                bfail.extend(f"{metric}: {item}" for item in mfail)
            intersection = len(gold_docs & returned_docs)
            entry["gold"] = {
                "gold_docs": len(gold_docs), "returned_docs": len(returned_docs),
                "intersection": intersection,
                "mappable_cases": sum(
                    1 for cid, row in qa.items()
                    if {str(x) for x in (row.get("gold_doc_ids") or [])} & {
                        str(c.get("doc_id")) for c in (
                            (retrieve.get(cid, {}).get("metadata") or {}).get("response") or {}
                        ).get("chunks", []) if isinstance(c, dict)
                    }
                ),
            }
            if gold_docs and intersection == 0:
                warnings.append(
                    "CORPUS_MISMATCH: 题卷 gold 文档标识与返回文档标识交集为 0；"
                    "该样例只能作为工程流程证据，不能作为有效召回/收益/恢复结论"
                )
            entry["ok"] = not bfail
            entry["failures"] = bfail
            details["batches"].append(entry)
            failures.extend(f"{batch_id}: {item}" for item in bfail)
        if batches:
            details["evidence_count"] = len(evidence_rows)
    finally:
        conn.close()
    formal_benefit_valid = (
        not failures
        and not any(w.startswith("CORPUS_MISMATCH") for w in warnings)
    )
    return {
        "ok": not failures, "failures": failures, "warnings": warnings,
        "formal_benefit_valid": formal_benefit_valid, "details": details,
    }


# ---------------------------------------------------------------------------
# Governance / ledger / archive audit
# ---------------------------------------------------------------------------


def audit_governance_bundle(
    *,
    management_db: str | Path,
    operations_ledger: str | Path,
    retest_ledger: str | Path | None,
    retest_store: str | Path | None,
    qa_path: str | Path | None,
    expected_source_run_id: str | None = None,
    restored_target: str | Path | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {}
    mp = Path(management_db)
    if not mp.is_file():
        return {"ok": False, "failures": ["MANAGEMENT_DB_MISSING"], "warnings": [],
                "details": details}
    conn = _ro(mp)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        requests = [dict(row) for row in conn.execute(
            "SELECT * FROM change_request ORDER BY id"
        )] if "change_request" in tables else []
        if not requests:
            failures.append("CHANGE_REQUEST_MISSING: 没有待核验的正式变更单")
        details["requests"] = []
        for request in requests:
            ref = str(request.get("chg_code"))
            rf: list[str] = []
            approvals = [dict(row) for row in conn.execute(
                "SELECT * FROM change_approval WHERE change_request_id = ? ORDER BY id", (request["id"],)
            )] if "change_approval" in tables else []
            approvers = {str(row.get("approver")) for row in approvals}
            # change_approval.approval_role stores signing order ("first"/"second");
            # the real approval role is approver_title (or detail.role).
            roles = {
                str(row.get("approver_title") or row.get("approval_role")) for row in approvals
            }
            decisions = {str(row.get("decision")) for row in approvals}
            risk_row = conn.execute(
                "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref = ?", (ref,)
            ).fetchone() if "handoff_proposal_risk" in tables else None
            risk = _json(risk_row[0], {}) if risk_row else {}
            policy_floor = int(request.get("required_approvals") or 0)
            risk_floor = int(risk.get("required_signatures") or 0) if isinstance(risk, dict) else 0
            required = max(policy_floor, risk_floor)
            if required < 2:
                rf.append(f"APPROVAL_FLOOR_TOO_LOW: required={required} 正式高风险变更至少需 2 人/2 角色")
            if len(approvals) != int(request.get("current_approvals") or 0):
                rf.append(f"APPROVAL_COUNT_MISMATCH: rows={len(approvals)} stored={request.get('current_approvals')}")
            if len(approvers) != len(approvals) or len(approvers) < required:
                rf.append(f"APPROVAL_IDENTITY_REUSED_OR_INSUFFICIENT: distinct={len(approvers)} required={required}")
            if len(roles) < min(2, required):
                rf.append(f"APPROVAL_ROLE_INSUFFICIENT: roles={sorted(roles)}")
            if decisions != {"approved"}:
                rf.append(f"APPROVAL_DECISION_INVALID: {sorted(decisions)}")
            events = [dict(row) for row in conn.execute(
                "SELECT event_type,actor,resulting_status FROM proposal_lifecycle_event WHERE proposal_id = ? ORDER BY id",
                (request["id"],),
            )] if "proposal_lifecycle_event" in tables else []
            ev_counts: dict[str, int] = {}
            for event in events:
                ev_counts[str(event["event_type"])] = ev_counts.get(str(event["event_type"]), 0) + 1
            approval_events = [e for e in events if e["event_type"] == "APPROVAL"]
            if len(approval_events) != len(approvals):
                rf.append(f"APPROVAL_EVENT_MISMATCH: events={len(approval_events)} rows={len(approvals)}")
            if {str(e["actor"]) for e in approval_events} != approvers:
                rf.append("APPROVAL_EVENT_ACTOR_MISMATCH: 审批事件与审批人记录不一致")
            status = str(request.get("status") or "")
            rollback_status = str(request.get("rollback_status") or "")
            impl_events = [e for e in events if e["event_type"] == "IMPLEMENTATION"]
            roll_events = [e for e in events if e["event_type"] == "ROLLBACK"]
            if status in ("APPLIED", "applied") or rollback_status != "NOT_REQUIRED":
                if len(impl_events) < 2 or not any(str(e["resulting_status"]) in ("APPLIED", "applied") for e in impl_events):
                    rf.append("IMPLEMENTATION_EVIDENCE_INCOMPLETE: 生效缺少请求+回执事实")
            if rollback_status == "ROLLED_BACK":
                if len(roll_events) < 2:
                    rf.append("ROLLBACK_EVIDENCE_INCOMPLETE: 撤销缺少请求+成功事实")
            # archive / closure
            evo_archive = [dict(row) for row in conn.execute(
                "SELECT * FROM evolution_archive WHERE proposal_id = ?", (request["id"],)
            )] if "evolution_archive" in tables else []
            rec_archive = [dict(row) for row in conn.execute(
                "SELECT * FROM rollback_recovery_archive WHERE proposal_ref = ?", (ref,)
            )] if "rollback_recovery_archive" in tables else []
            event_rows = [dict(row) for row in conn.execute(
                "SELECT * FROM event"
            )] if "event" in tables else []
            closed_events = [e for e in event_rows if str(e.get("status")) == "closed"]
            if closed_events and not evo_archive:
                rf.append("CLOSED_WITHOUT_GAIN_ARCHIVE: 事件已关单但无同单收益归档（仅恢复归档不算收益）")
            if evo_archive and rec_archive:
                for item in evo_archive:
                    if item.get("verdict") in ("recovery_verified", "rollback_recovery"):
                        rf.append("ARCHIVE_TYPE_CONFLATED: 恢复验证被误写入收益归档")
            if evo_archive:
                for item in evo_archive:
                    if item.get("gain_value") is None:
                        rf.append("GAIN_ARCHIVE_MISSING_VALUE: 收益归档缺少实测增益")
            details["requests"].append({
                "proposal_ref": ref, "status": status, "rollback_status": rollback_status,
                "required": required, "approvals": len(approvals),
                "distinct_approvers": len(approvers), "roles": sorted(roles),
                "events": ev_counts,
                "evolution_archive": len(evo_archive),
                "rollback_recovery_archive": len(rec_archive),
            })
            failures.extend(f"{ref}: {item}" for item in rf)
        # run log presence for source run
        run_ids = [str(r[0]) for r in conn.execute("SELECT run_code FROM run")] if "run" in tables else []
        details["runs"] = run_ids
        if expected_source_run_id:
            if expected_source_run_id not in run_ids:
                failures.append(f"SOURCE_RUN_MISSING: {expected_source_run_id}")
            run_row = conn.execute(
                "SELECT id,status FROM run WHERE run_code = ?", (expected_source_run_id,)
            ).fetchone()
            if run_row is not None and "run_log" in tables:
                log_count = conn.execute(
                    "SELECT COUNT(*) FROM run_log WHERE run_id = ?", (run_row["id"],)
                ).fetchone()[0]
                details["source_run_log_rows"] = int(log_count)
                if log_count <= 0:
                    failures.append("RUN_LOG_MISSING: 来源 RUN 缺少执行日志")
                if str(run_row["status"]) != "completed":
                    failures.append(f"SOURCE_RUN_NOT_COMPLETED: {run_row['status']}")
        # retest/archive link facts
        recovery = [dict(row) for row in conn.execute("SELECT * FROM rollback_recovery_archive")] if "rollback_recovery_archive" in tables else []
        details["recovery_archives"] = len(recovery)
    finally:
        conn.close()

    # Operations ledger: physical write counts + hash chain.
    op_path = Path(operations_ledger)
    if not op_path.is_file():
        failures.append("OPERATIONS_LEDGER_MISSING")
        operations: list[dict[str, Any]] = []
    else:
        oconn = _ro(op_path)
        try:
            operations = [dict(row) for row in oconn.execute("SELECT * FROM operation ORDER BY rowid")]
        finally:
            oconn.close()
    details["operations"] = [
        {"kind": op.get("kind"), "before": op.get("before_version"), "after": op.get("after_version"),
         "receipt_status": (_json(op.get("receipt"), {}) or {}).get("status")}
        for op in operations
    ]
    apply_ops = [op for op in operations if op.get("kind") == "apply"]
    rollback_ops = [op for op in operations if op.get("kind") == "rollback"]
    if len(apply_ops) > 1:
        failures.append(f"DUPLICATE_PHYSICAL_APPLY: apply 操作 {len(apply_ops)} 次（必须恰好 1 次）")
    if len(rollback_ops) > 1:
        failures.append(f"DUPLICATE_PHYSICAL_ROLLBACK: rollback 操作 {len(rollback_ops)} 次（必须恰好 1 次）")
    for op in apply_ops:
        receipt = _json(op.get("receipt"), {}) or {}
        if receipt.get("status") not in ("APPLIED", "applied"):
            failures.append(f"APPLY_RECEIPT_NOT_SUCCESS: {receipt.get('status')}")
        if receipt.get("is_mock") is True:
            failures.append("APPLY_RECEIPT_MOCK: 物理写入回执 is_mock=true")
    for op in rollback_ops:
        receipt = _json(op.get("receipt"), {}) or {}
        if receipt.get("status") not in ("SUCCEEDED", "succeeded", "APPLIED", "applied"):
            failures.append(f"ROLLBACK_RECEIPT_NOT_SUCCESS: {receipt.get('status')}")
        if receipt.get("is_mock") is True:
            failures.append("ROLLBACK_RECEIPT_MOCK: 撤销回执 is_mock=true")
    if apply_ops and rollback_ops:
        if apply_ops[0].get("after_version") != rollback_ops[0].get("before_version"):
            failures.append("VERSION_CHAIN_BROKEN: rollback.before != apply.after")
        if rollback_ops[0].get("after_version") != apply_ops[0].get("before_version"):
            failures.append("VERSION_CHAIN_BROKEN: rollback.after != apply.before（未恢复基线）")
    if rollback_ops and restored_target is not None:
        target_path = Path(restored_target)
        if target_path.is_file():
            # The ledger binds the canonical state digest, not raw file bytes
            # (indentation/trailing newline are not part of the change state).
            try:
                target_state = json.loads(target_path.read_text(encoding="utf-8"))
                canonical = json.dumps(
                    target_state, ensure_ascii=False, sort_keys=True,
                    allow_nan=False, separators=(",", ":"),
                )
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                expected_digest = "sha256:" + digest
            except Exception as exc:  # noqa: BLE001
                expected_digest = ""
                failures.append(f"RESTORED_TARGET_INVALID_JSON: {type(exc).__name__}")
            after = str(rollback_ops[0].get("after_version") or "")
            if expected_digest and after != expected_digest:
                failures.append("RESTORED_TARGET_DIGEST_MISMATCH: 恢复目标文件与账本 after_version 不一致")
        else:
            failures.append("RESTORED_TARGET_MISSING")

    # Retest ledger + store + archive cross-check.
    retest_details: dict[str, Any] = {}
    if retest_ledger is not None:
        rl = Path(retest_ledger)
        if not rl.is_file():
            failures.append("RETEST_LEDGER_MISSING")
        else:
            rconn = _ro(rl)
            try:
                rows = [dict(row) for row in rconn.execute("SELECT * FROM retest_requests")]
            finally:
                rconn.close()
            retest_details["ledger_rows"] = len(rows)
            if len(rows) != 1:
                failures.append(f"RETEST_LEDGER_ROW_COUNT: {len(rows)} != 1")
            for row in rows:
                request = _json(row.get("request_json"), {}) or {}
                binding = request.get("binding") if isinstance(request.get("binding"), dict) else {}
                if str(row.get("status")) != "completed":
                    failures.append(f"RETEST_LEDGER_NOT_COMPLETED: {row.get('status')}")
                if int(row.get("attempts") or 0) != 1:
                    failures.append(f"RETEST_ATTEMPTS: {row.get('attempts')} != 1")
                if row.get("error") or row.get("lease_owner"):
                    failures.append(f"RETEST_LEDGER_UNRESOLVED: error={row.get('error')} lease={row.get('lease_owner')}")
                if not row.get("run_id") or not row.get("batch_id"):
                    failures.append("RETEST_LEDGER_RUN_BATCH_MISSING")
                if recovery:
                    arch = recovery[0]
                    if str(row.get("task_id")) != str(arch.get("task_id")):
                        failures.append("ARCHIVE_TASK_MISMATCH: 恢复归档与复测账本 task_id 不一致")
                    if str(row.get("batch_id")) != str((_json(arch.get("batch_json"), {}) or {}).get("batch_id")):
                        failures.append("ARCHIVE_BATCH_MISMATCH: 恢复归档 batch_id 与账本不一致")
                    if str(binding.get("cycle_id")) != str(arch.get("cycle_id")):
                        failures.append("ARCHIVE_CYCLE_MISMATCH: 恢复归档 cycle_id 与复测请求不一致")
                    if str(binding.get("proposal_ref")) != str(arch.get("proposal_ref")):
                        failures.append("ARCHIVE_PROPOSAL_MISMATCH: 恢复归档 proposal_ref 与复测请求不一致")
                    if str(arch.get("verdict")) not in ("recovery_verified", "rollback_recovery"):
                        failures.append(f"ARCHIVE_VERDICT_INVALID: {arch.get('verdict')}")
                retest_details["task_id"] = row.get("task_id")
                retest_details["run_id"] = row.get("run_id")
                retest_details["batch_id"] = row.get("batch_id")
    if retest_store is not None and qa_path is not None:
        store_audit = audit_retest_store(
            retest_store, qa_path=qa_path,
            expected_run_id=(retest_details.get("run_id") if retest_details else None),
        )
        retest_details["store_audit"] = {
            "ok": store_audit["ok"], "failures": store_audit["failures"][:20],
            "warnings": store_audit["warnings"],
            "formal_benefit_valid": store_audit["formal_benefit_valid"],
            "evidence_count": store_audit["details"].get("evidence_count"),
        }
        failures.extend(store_audit["failures"])
        warnings.extend(store_audit["warnings"])
        if retest_details.get("batch_id"):
            found = [
                batch for batch in store_audit["details"].get("batches", [])
                if str(batch.get("batch_id")) == str(retest_details["batch_id"])
            ]
            if not found:
                failures.append("RETEST_STORE_BATCH_NOT_FOUND: 账本 batch_id 在复测报告库中不存在")
            elif retest_details.get("run_id"):
                if retest_details["run_id"] not in (found[0].get("run_ids") or []):
                    failures.append("RETEST_STORE_RUN_MISMATCH: 账本 run_id 与报告库批次映射不一致")
        if recovery and store_audit["details"].get("batches"):
            batch0 = store_audit["details"]["batches"][0]
            arch_batch = str((_json(recovery[0].get("batch_json"), {}) or {}).get("batch_id"))
            if arch_batch and arch_batch != str(batch0.get("batch_id")):
                failures.append("ARCHIVE_STORE_BATCH_MISMATCH: 恢复归档指向的批次不在复测报告库")
    details["retest"] = retest_details
    formal_benefit_valid = not failures and not any(
        warning.startswith("CORPUS_MISMATCH") for warning in warnings
    )
    return {
        "ok": not failures, "failures": failures, "warnings": warnings,
        "formal_benefit_valid": formal_benefit_valid, "details": details,
    }


__all__ = ["audit_retest_store", "audit_governance_bundle", "load_qa"]
