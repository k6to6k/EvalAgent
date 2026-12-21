"""Idempotent, provenance-preserving handoff of the original S4 candidate proposal.

The legacy ``candidate_proposal`` entry wrote its real online proposal into a
standalone ``SqliteProposalStore``.  This bridge publishes *that exact
proposal* (same reference, run, round, proposal id and canonical payload) into
a fresh v1.3 formal handoff database, so the formal management service can
list and inspect the same original proposal.

It never edits the source databases, never calls a model, and never recomputes
metrics.  The two tool facts cited by the proposal (``statistics.json`` from
the original run) are packaged as controlled action-evidence payloads with
their original statistics and source digests.  The legacy entry did not save
its full recipe/attribution prose, so the required formal projection rows are
derived only from fields present in the original proposal and run log; this is
recorded explicitly in the import manifest.

This is a legacy, explicit-only bridge migrated from B (2026-12-21).  It is
not imported by the default serve/formal wiring and must not be used to
replace, upgrade or fabricate the default formal proposal stream.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from openkb_eval.agent_core.models import ProposalStatus, TriggerLevel
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.handoff_action_store import HandoffActionStore
from openkb_eval.evolve.handoff_proposal_store import FormalProposalStore
from openkb_eval.evolve.handoff_run_store import (
    DEFAULT_DDL,
    HandoffRunStore,
    initialize_v12,
)
from openkb_eval.evolve.proposal_store import (
    ProposalSubmission,
    _prepare,
)


class CandidateHandoffError(RuntimeError):
    """The original proposal or its provenance cannot be bridged safely."""


@dataclass(frozen=True)
class CandidateImportResult:
    created: bool
    proposal_ref: str
    database: Path
    evidence_dir: Path
    manifest_path: Path
    manifest: dict[str, Any]


def _sha(raw: bytes) -> str:
    return sha256(raw).hexdigest()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _source_hashes(source_dir: Path) -> dict[str, str]:
    names = ("proposals.sqlite3", "runs.sqlite3", "incidents.sqlite3", "run.json", "statistics.json")
    names = (*names, "proposal.json")
    result: dict[str, str] = {}
    for name in names:
        path = source_dir / name
        if not path.is_file():
            raise CandidateHandoffError(f"原始候选运行缺少文件：{name}")
        result[name] = _sha(path.read_bytes())
    return result


def _read_source(source_dir: Path) -> dict[str, Any]:
    proposal_db = source_dir / "proposals.sqlite3"
    try:
        with closing(sqlite3.connect(
            proposal_db.resolve().as_uri() + "?mode=ro", uri=True,
        )) as conn:
            rows = conn.execute(
                "SELECT proposal_ref, run_id, round, proposal_id, payload FROM change_proposal "
                "ORDER BY proposal_ref",
            ).fetchall()
            events = conn.execute(
                "SELECT event_ref, proposal_ref, occurred_at, event_type, actor, prior_status, "
                "resulting_status, sequence, detail_json FROM proposal_lifecycle_event "
                "ORDER BY proposal_ref, sequence",
            ).fetchall()
            risks = conn.execute(
                "SELECT proposal_ref, decision_json FROM proposal_risk_snapshot",
            ).fetchall()
    except sqlite3.Error as exc:
        raise CandidateHandoffError("无法只读打开原始候选提案库") from exc
    if len(rows) != 1 or len(events) != 1 or len(risks) != 1:
        raise CandidateHandoffError("迁移要求原始库恰有一张候选提案及其初始入队事件/风险快照")
    ref, run_id, round_no, proposal_id, payload = rows[0]
    try:
        submission = ProposalSubmission.model_validate_json(payload)
    except Exception as exc:
        raise CandidateHandoffError("原始提案载荷无法解析") from exc
    expected_ref, expected_payload = _prepare(submission)
    if (
        submission.run_id != run_id or submission.round != round_no
        or submission.proposal.proposal_id != proposal_id
        or ref != expected_ref or payload != expected_payload
    ):
        raise CandidateHandoffError("原始提案载荷、编号或来源绑定不一致，拒绝迁移")
    try:
        published = json.loads((source_dir / "proposal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CandidateHandoffError("原始 proposal.json 缺失或损坏") from exc
    published_core = {k: v for k, v in published.items() if k != "lifecycle_event_refs"}
    stored_core = {
        k: v for k, v in submission.proposal.model_dump(mode="json").items()
        if k != "lifecycle_event_refs"
    }
    published_refs = published.get("lifecycle_event_refs")
    if (
        published_core != stored_core
        or published_refs not in ([], [ref.replace("proposal:", "proposal-event:", 1)])
    ):
        raise CandidateHandoffError("原始库载荷与原始 proposal.json 正文不一致，拒绝迁移")
    if submission.is_mock or submission.proposal.proposal_type.value != "retrieval_config":
        raise CandidateHandoffError("本桥接仅用于真实在线 retrieval_config 原提案")
    event_ref, event_proposal_ref, occurred_at, event_type, actor, prior, resulting, sequence, detail = events[0]
    if (
        event_proposal_ref != ref or event_type != "QUEUED_FOR_APPROVAL"
        or prior != "PENDING" or resulting != "PENDING" or sequence != 0
        or event_ref != ref.replace("proposal:", "proposal-event:", 1)
    ):
        raise CandidateHandoffError("原始候选提案已不处于唯一初始待审批状态，拒绝丢失后续历史")
    risk = json.loads(risks[0][1])
    if risks[0][0] != ref or not isinstance(risk, dict):
        raise CandidateHandoffError("原始风险快照损坏或错绑")
    try:
        run_doc = json.loads((source_dir / "run.json").read_text(encoding="utf-8"))
        statistics = json.loads((source_dir / "statistics.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CandidateHandoffError("原始 run.json / statistics.json 缺失或损坏") from exc
    if (
        run_doc.get("run_id") != submission.run_id
        or run_doc.get("terminal_state") != "COMPLETED"
        or not isinstance(run_doc.get("stages"), list) or not run_doc["stages"]
        or not isinstance(run_doc.get("perception"), dict)
        or run_doc["perception"].get("outcome") != "INCIDENT"
        or not isinstance(statistics, dict)
    ):
        raise CandidateHandoffError("原始运行日志与提案来源不一致")
    incident = run_doc["perception"].get("incident")
    if not isinstance(incident, dict) or incident.get("target_id") != submission.target_id:
        raise CandidateHandoffError("原始 Incident 缺失或目标不一致")
    if incident.get("incident_id") != submission.proposal.incident_ref:
        raise CandidateHandoffError("提案 Incident 与原运行日志不一致")
    evidence_mapping: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in submission.evidence:
        if item.evidence_id in seen or item.is_mock or item.source.value != "METRIC_RESULT":
            raise CandidateHandoffError("原始行动证据别名重复、为 Mock 或来源不受支持")
        seen.add(item.evidence_id)
        locator = item.locator
        if not locator.startswith(f"report://{submission.run_id.removeprefix('S4-')}/"):
            raise CandidateHandoffError("原始证据定位未指向本候选批次")
        tool = locator.rsplit("/", 1)[-1]
        facts = statistics.get(tool)
        if not isinstance(facts, dict):
            raise CandidateHandoffError(f"原始 statistics.json 缺少工具事实：{tool}")
        evidence_mapping.append({
            "local_id": item.evidence_id, "tool": tool, "locator": locator,
            "produced_by_step": item.produced_by_step, "facts": facts,
            "source_document": "statistics.json", "statistics_sha256": _sha(
                (source_dir / "statistics.json").read_bytes(),
            ),
        })
    if [item["produced_by_step"] for item in evidence_mapping] != list(
        range(1, len(evidence_mapping) + 1)
    ):
        raise CandidateHandoffError("原始证据步骤顺序不连续")
    source_hashes = _source_hashes(source_dir)
    return {
        "submission": submission, "payload": payload, "payload_sha256": _sha(payload.encode("utf-8")),
        "proposal_ref": ref, "event_ref": event_ref, "occurred_at": occurred_at, "actor": actor,
        "run_doc": run_doc, "incident": incident, "evidence": evidence_mapping,
        "risk": risk, "source_hashes": source_hashes, "statistics": statistics,
    }


def _build(
    stage_db: Path, stage_evidence: Path, source: dict[str, Any],
) -> dict[str, Any]:
    submission: ProposalSubmission = source["submission"]
    proposal = submission.proposal
    run_doc = source["run_doc"]
    incident = source["incident"]
    source_dir = source["source_dir"]
    stage_evidence.mkdir(parents=True, exist_ok=True)
    if any(stage_evidence.iterdir()):
        raise CandidateHandoffError("正式证据目录非空，拒绝混入既有文件")
    stage_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(stage_db)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        initialize_v12(conn, DEFAULT_DDL)
        conn.execute("BEGIN IMMEDIATE")
        try:
            total_calls = int((run_doc.get("total_cost") or {}).get("llm_calls") or 1)
            probes = tuple(item["tool"] for item in source["evidence"])
            store = HandoffRunStore(
                conn, run_id=submission.run_id, target_id=submission.target_id,
                level=TriggerLevel(run_doc["trigger"]["level"]),
                llm_call_limit=max(1, total_calls), probes=probes, is_mock=False,
                system_code=submission.target_id, adapter_code="candidate-metric-replay",
                adapter_name="candidate_batch_replay",
                endpoint=f"report://{submission.run_id.removeprefix('S4-')}/candidate",
                mode="blackbox", operator=source["actor"] or "candidate_proposal",
            )
            HandoffActionStore(
                conn, stage_evidence, lambda _ctx: None, is_mock=False,
            ).create_schema()
            loop_id = int(store.loop_id)
            trigger_run_id = int(store.trigger_batch_id)
            adapter_id = int(store.adapter_id)
            window = (incident.get("metric_window") or [None])[0]
            if not isinstance(window, dict) or not window.get("points"):
                raise CandidateHandoffError("原始 Incident 缺少指标窗口")
            point = window["points"][-1]
            coverage = ((run_doc.get("perception") or {}).get("detail") or {}).get("rule_coverage") or []
            target = None
            for item in coverage:
                if isinstance(item, dict) and isinstance(item.get("latest_target"), dict):
                    target = item["latest_target"].get("value")
                    break
            metric_value = float(point["value"])
            target_value = float(target if target is not None else 0.9)
            trigger_time = str(incident.get("triggered_at") or run_doc["trigger"]["timestamp"])
            event_cur = conn.execute(
                "INSERT INTO event(event_code, metric_code, adapter_id, run_id, metric_value, "
                "target_value, breach_value, breach_desc, level, status, target_id, trigger_type, "
                "metric_ids_json, metric_window_json, dataset_versions_json, rule_refs_json, "
                "evidence_refs_json, capability_snapshot_ref, summary, outcome, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    incident["incident_id"], str(window.get("metric_id") or incident["metric_ids"][0]),
                    adapter_id, trigger_run_id, metric_value, target_value, target_value - metric_value,
                    str(incident.get("summary") or ""), str(run_doc["trigger"]["level"]), "open",
                    submission.target_id, str(incident.get("trigger_type") or "metric_drop"),
                    json.dumps(incident.get("metric_ids") or [], ensure_ascii=False),
                    json.dumps(incident.get("metric_window") or [], ensure_ascii=False),
                    json.dumps(incident.get("dataset_versions") or [], ensure_ascii=False),
                    json.dumps(incident.get("rule_refs") or [], ensure_ascii=False),
                    json.dumps(incident.get("evidence_refs") or [], ensure_ascii=False),
                    incident.get("capability_snapshot_ref"), str(incident.get("summary") or ""),
                    "INCIDENT", trigger_time,
                ),
            )
            event_id = int(event_cur.lastrowid)
            stages = run_doc["stages"]
            llm_calls = int((run_doc.get("total_cost") or {}).get("llm_calls") or 0)
            conn.execute(
                "UPDATE evolution_loop SET event_id=?, trigger_desc=?, stage=5, "
                "stage_status='waiting_approval', stage_progress=?, plan_ref=?, llm_calls=?, "
                "llm_limit=?, finished_at=?, terminal_state=?, completed_scope=?, stages_json=?, "
                "total_cost_json=?, mock_boundary_json=?, rules_version=?, perception_json=? "
                "WHERE id=?",
                (
                    event_id, str(incident.get("summary") or ""),
                    json.dumps({"round": submission.round, "status": "QUEUED"}, ensure_ascii=False),
                    submission.recipe_id, llm_calls, max(llm_calls, 1),
                    str(stages[-1].get("ended_at") or stages[-1].get("started_at") or trigger_time),
                    str(run_doc.get("terminal_state") or "COMPLETED"),
                    str(run_doc.get("completed_scope") or ""),
                    json.dumps(stages, ensure_ascii=False),
                    json.dumps(run_doc.get("total_cost") or {}, ensure_ascii=False),
                    json.dumps(run_doc.get("mock_boundary") or {}, ensure_ascii=False),
                    str(run_doc.get("rules_version") or ""),
                    json.dumps(run_doc["perception"], ensure_ascii=False), loop_id,
                ),
            )
            conn.execute(
                "UPDATE handoff_run_link SET log_json=? WHERE loop_id=?",
                ((source_dir / "run.json").read_text(encoding="utf-8"), loop_id),
            )
            # The legacy entry persisted the proposal but not the full recipe/attribution
            # prose.  These projection rows contain only explicitly derived fields.
            steps = [
                {
                    "step_id": index, "tool": item["tool"], "params": {},
                    "purpose": f"原专用入口保存的 {item['tool']} 工具事实（迁移投影）",
                    "expected_evidence": item["locator"],
                    "stop_condition": "使用原始 statistics.json 中已有事实，不重新计算",
                }
                for index, item in enumerate(source["evidence"], 1)
            ]
            dataset_refs = [
                {"dataset_id": str(ds).split("@", 1)[0], "dataset_version": str(ds).split("@", 1)[-1]}
                for ds in (incident.get("dataset_versions") or [])
            ]
            planning_end = next((
                stage.get("ended_at") for stage in stages if stage.get("stage") == "PLANNING"
            ), None) or trigger_time
            recipe_cur = conn.execute(
                "INSERT INTO eval_recipe(recipe_code, event_id, loop_id, round, version, intent, "
                "steps_json, dataset_refs_json, sampling_intent_json, execution_policy_ref, "
                "rationale, validation_status, validation_errors_json, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    submission.recipe_id, event_id, loop_id, submission.round, 1,
                    "原专用入口已执行计划；正式迁移仅恢复原 recipe_id、工具顺序与证据映射",
                    json.dumps(steps, ensure_ascii=False),
                    json.dumps(dataset_refs, ensure_ascii=False),
                    json.dumps({
                        "strategy": "original_all_cases",
                        "sample_size": int((source["evidence"][0].get("facts") or {}).get("total") or 0),
                        "source": "original_statistics.json",
                    }, ensure_ascii=False),
                    "candidate_proposal_original_replay",
                    "原专用入口未保存完整 recipe 正文；投影字段只引用原提案和原始工具事实，不新增业务结论",
                    "PASSED", None, str(planning_end),
                ),
            )
            recipe_id = int(recipe_cur.lastrowid)
            # Package the original statistics facts into controlled evidence files.
            evidence_codes: dict[str, str] = {}
            imported_evidence: list[dict[str, Any]] = []
            formal_evidence_refs: list[dict[str, Any]] = []
            for item, step_row in zip(source["evidence"], range(1, len(steps) + 1), strict=True):
                local_id = item["local_id"]
                code = f"{submission.run_id}-r{submission.round}-{local_id}"
                evidence_codes[local_id] = code
                payload = {
                    "evidence": {
                        "evidence_id": local_id, "is_mock": False, "locator": item["locator"],
                        "produced_by_step": item["produced_by_step"],
                        "source": "METRIC_RESULT",
                        "summary": f"原候选运行 statistics.json 的 {item['tool']} 事实",
                        "supports": proposal.rationale,
                    },
                    "payload": {
                        "origin": "original_candidate_proposal_artifact",
                        "original_run_id": submission.run_id,
                        "original_tool": item["tool"],
                        "original_statistics": item["facts"],
                        "source_document": "statistics.json",
                        "source_document_sha256": item["statistics_sha256"],
                        "note": "按正式行动证据包线封装原运行已保存事实；未重新计算或修改数值",
                    },
                    "tool": item["tool"],
                }
                raw = _json_bytes(payload)
                digest = _sha(raw)
                payload_path = (stage_evidence / f"{sha256(code.encode('utf-8')).hexdigest()[:24]}.json").resolve()
                payload_path.write_bytes(raw)
                created = utcnow().isoformat()
                ev_cur = conn.execute(
                    "INSERT INTO evidence(evidence_code, evidence_type, title, detail, payload_ref, "
                    "payload_digest, related_run_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        code, "metric", f"原始工具事实 {item['tool']}",
                        f"{submission.run_id} 的 statistics.json 已存事实；未重算",
                        str(payload_path), digest, trigger_run_id, created,
                    ),
                )
                formal_evidence_id = int(ev_cur.lastrowid)
                step_json = json.dumps({
                    "step_id": step_row, "tool": item["tool"], "status": "OK",
                    "evidence_refs": [local_id], "error_code": None, "error_message": None,
                    "duration_ms": 0, "retry_count": 0, "is_mock": False,
                }, ensure_ascii=False, separators=(",", ":"))
                step_cur = conn.execute(
                    "INSERT INTO handoff_step_result(recipe_id, step_id, tool, result_json, "
                    "diagnostic_id, task_id, batch_id, related_run_id) VALUES (?,?,?,?,?,?,?,?)",
                    (recipe_id, step_row, item["tool"], step_json, None, None, None, trigger_run_id),
                )
                step_id = int(step_cur.lastrowid)
                conn.execute(
                    "INSERT INTO handoff_evidence(evidence_code, local_evidence_id, step_result_id, "
                    "evidence_id, source, payload_ref, payload_digest) VALUES (?,?,?,?,?,?,?)",
                    (code, local_id, step_id, formal_evidence_id, "METRIC_RESULT", str(payload_path), digest),
                )
                imported_evidence.append({
                    "local_id": local_id, "evidence_code": code, "step": step_row,
                    "tool": item["tool"], "payload_ref": str(payload_path),
                    "payload_digest": digest, "formal_evidence_id": formal_evidence_id,
                    "step_result_id": step_id,
                })
                formal_evidence_refs.append({
                    "evidence_id": local_id, "source": "METRIC_RESULT",
                    "locator": item["locator"], "supports": proposal.rationale,
                    "evidence_code": code,
                })
            attribution_cur = conn.execute(
                "INSERT INTO attribution_record(attribution_code, event_id, loop_id, round, "
                "status, root_cause_class, hypothesis, evidence_chain_json, contradicting_json, "
                "missing_evidence_json, confidence_note, needs_further_probe, proposed_checks_json, "
                "source_run_ids_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    proposal.attribution_ref, event_id, loop_id, submission.round,
                    "SUFFICIENT_EVIDENCE", "RETRIEVAL", proposal.rationale,
                    json.dumps(formal_evidence_refs, ensure_ascii=False),
                    json.dumps(["原专用入口未持久化独立的 contradicting 字段"], ensure_ascii=False),
                    json.dumps(["原专用入口未持久化独立的 missing_evidence 字段"], ensure_ascii=False),
                    proposal.expected_gain, 0, json.dumps([], ensure_ascii=False),
                    json.dumps([submission.run_id], ensure_ascii=False), source["occurred_at"],
                ),
            )
            attribution_id = int(attribution_cur.lastrowid)
            formal_store = FormalProposalStore(conn, payload_root=stage_evidence)
            formal_store.save_drafts(
                loop_id, attribution_id, [submission], evidence_codes=evidence_codes,
            )
            # Preserve the original queue timestamp (and deterministic initial event ref).
            conn.execute(
                "UPDATE handoff_proposal_draft SET created_at=? WHERE proposal_ref=?",
                (source["occurred_at"], source["proposal_ref"]),
            )
            queued = formal_store.enqueue([submission])
            if len(queued) != 1 or queued[0].record is None or not queued[0].created:
                raise CandidateHandoffError("正式入队未创建原提案")
            conn.execute(
                "UPDATE handoff_proposal_queue SET occurred_at=? WHERE proposal_ref=?",
                (source["occurred_at"], source["proposal_ref"]),
            )
            record = formal_store.get(source["proposal_ref"])
            if (
                record is None or record.status is not ProposalStatus.PENDING
                or record.later_events or record.event.occurred_at.isoformat() != source["occurred_at"]
                or record.event.event_ref != source["event_ref"]
            ):
                raise CandidateHandoffError("正式原提案回读与原始入队事件不一致")
            stored_risk = json.loads(conn.execute(
                "SELECT decision_json FROM handoff_proposal_risk WHERE proposal_ref=?",
                (source["proposal_ref"],),
            ).fetchone()[0])
            for field in ("declared", "effective", "required_signatures"):
                if stored_risk.get(field) != source["risk"].get(field):
                    raise CandidateHandoffError(f"正式风险快照字段 {field} 与原快照不一致")
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()
    return {
        "loop_id": loop_id, "attribution_id": attribution_id, "recipe_id": recipe_id,
        "trigger_run_id": trigger_run_id, "evidence": imported_evidence,
        "event_id": event_id,
    }


def _manifest(
    source: dict[str, Any], database: Path, evidence_dir: Path, build: dict[str, Any],
) -> dict[str, Any]:
    submission: ProposalSubmission = source["submission"]
    return {
        "schema": "openkb-eval.candidate-handoff-import/v1",
        "kind": "original_real_candidate_proposal_formal_handoff",
        "proposal_ref": source["proposal_ref"],
        "proposal_id": submission.proposal.proposal_id,
        "payload_sha256": source["payload_sha256"],
        "canonical_payload_preserved": True,
        "run_id": submission.run_id, "round": submission.round, "recipe_id": submission.recipe_id,
        "target_id": submission.target_id, "is_mock": submission.is_mock,
        "source_files_sha256": source["source_hashes"],
        "source_event": {
            "event_ref": source["event_ref"], "occurred_at": source["occurred_at"],
            "actor": source["actor"], "event_type": "QUEUED_FOR_APPROVAL",
        },
        "formal": {
            "database": str(database.resolve()), "evidence_dir": str(evidence_dir.resolve()),
            "loop_id": build["loop_id"], "attribution_id": build["attribution_id"],
            "recipe_id": build["recipe_id"], "trigger_run_id": build["trigger_run_id"],
            "evidence": build["evidence"],
            "source_statistics": source["statistics"],
            "original_proposal_body_modified": False,
            "note": (
                "原专用入口只保存提案与统计/运行日志；recipe 与 attribution 的展示性正文"
                "为可核验投影，原提案 ref、载荷、证据定位、工具数值和入队事件时间保持不变。"
            ),
        },
    }


def _validate_existing(
    database: Path, evidence_dir: Path, manifest_path: Path, source: dict[str, Any],
) -> CandidateImportResult:
    if not manifest_path.is_file():
        raise CandidateHandoffError("正式交接库已存在但缺少导入清单，拒绝覆盖或猜测")
    try:
        saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CandidateHandoffError("导入清单损坏") from exc
    if (
        saved.get("schema") != "openkb-eval.candidate-handoff-import/v1"
        or saved.get("source_files_sha256") != source["source_hashes"]
        or saved.get("proposal_ref") != source["proposal_ref"]
        or saved.get("payload_sha256") != source["payload_sha256"]
    ):
        raise CandidateHandoffError("导入清单与原始来源不一致，拒绝将不同运行视为幂等重放")
    try:
        conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            formal = FormalProposalStore(conn, payload_root=evidence_dir)
            record = formal.get(source["proposal_ref"])
            if record is None:
                raise CandidateHandoffError("导入清单存在但正式库找不到原提案")
            _, payload = _prepare(record.submission)
            if payload != source["payload"]:
                raise CandidateHandoffError("正式库原提案载荷已偏离原始载荷")
            queue = conn.execute(
                "SELECT d.created_at, d.run_id, d.round, q.occurred_at, q.event_ref "
                "FROM handoff_proposal_draft d JOIN handoff_proposal_queue q "
                "ON q.proposal_ref=d.proposal_ref WHERE d.proposal_ref=?",
                (source["proposal_ref"],),
            ).fetchone()
            if (
                queue is None or queue["created_at"] != source["occurred_at"]
                or queue["occurred_at"] != source["occurred_at"]
                or queue["event_ref"] != source["event_ref"]
                or queue["run_id"] != source["submission"].run_id
                or int(queue["round"]) != source["submission"].round
            ):
                raise CandidateHandoffError("正式草案与原始来源绑定不一致")
            draft = conn.execute(
                "SELECT evidence_codes_json FROM handoff_proposal_draft WHERE proposal_ref=?",
                (source["proposal_ref"],),
            ).fetchone()
            codes = json.loads(draft["evidence_codes_json"])
            if len(codes) != len(source["evidence"]):
                raise CandidateHandoffError("正式证据映射数量不一致")
            for code in codes:
                row = conn.execute(
                    "SELECT h.payload_ref,h.payload_digest,h.local_evidence_id FROM handoff_evidence h "
                    "JOIN evidence f ON f.id=h.evidence_id WHERE h.evidence_code=?",
                    (code,),
                ).fetchone()
                if row is None:
                    raise CandidateHandoffError("正式行动证据映射缺失")
                path = Path(row["payload_ref"]).resolve()
                raw = path.read_bytes()
                if (
                    not path.is_relative_to(evidence_dir.resolve())
                    or _sha(raw) != row["payload_digest"]
                ):
                    raise CandidateHandoffError("正式行动证据正文缺失、越界或摘要不符")
                archive = json.loads(raw)
                if (archive.get("evidence") or {}).get("evidence_id") != row["local_evidence_id"]:
                    raise CandidateHandoffError("正式行动证据别名不一致")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CandidateHandoffError("无法只读核验既有正式交接库") from exc
    return CandidateImportResult(
        created=False, proposal_ref=source["proposal_ref"], database=database,
        evidence_dir=evidence_dir, manifest_path=manifest_path, manifest=saved,
    )


def import_candidate_proposal(
    source_dir: str | Path, *, output_database: str | Path,
    manifest_path: str | Path | None = None, evidence_dir: str | Path | None = None,
) -> CandidateImportResult:
    """Bridge the original real candidate proposal into a new formal handoff DB."""
    source_dir = Path(source_dir).resolve()
    database = Path(output_database).resolve()
    evidence = Path(evidence_dir).resolve() if evidence_dir is not None else database.with_name(
        database.name + ".evidence",
    )
    manifest = Path(manifest_path).resolve() if manifest_path is not None else database.with_suffix(
        ".import.json",
    )
    source = _read_source(source_dir)
    source["source_dir"] = source_dir
    if database.exists():
        return _validate_existing(database, evidence, manifest, source)
    if manifest.exists():
        raise CandidateHandoffError("正式库不存在但导入清单已存在，拒绝覆盖残留状态")
    if evidence.exists() and any(evidence.iterdir()):
        raise CandidateHandoffError("正式证据目录非空但正式库不存在，拒绝覆盖残留状态")
    database.parent.mkdir(parents=True, exist_ok=True)
    stage_root = database.parent / f".{database.name}.import-{uuid4().hex}"
    stage_db = stage_root / database.name
    evidence_existed = evidence.exists()
    if evidence_existed and any(evidence.iterdir()):
        raise CandidateHandoffError("正式证据目录非空但正式库不存在，拒绝覆盖残留状态")
    evidence.mkdir(parents=True, exist_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Payload references in the staged DB point at their final controlled
        # evidence paths, so moving only the DB keeps every digest link valid.
        build = _build(stage_db, evidence, source)
        record_manifest = _manifest(source, database, evidence, build)
        os.replace(stage_db, database)
        stage_root.rmdir()
        temp_manifest = manifest.with_name(manifest.name + f".tmp-{uuid4().hex}")
        temp_manifest.write_text(
            json.dumps(record_manifest, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        os.replace(temp_manifest, manifest)
        # Update manifest with final paths only; payload digests were already final.
        return CandidateImportResult(
            created=True, proposal_ref=source["proposal_ref"], database=database,
            evidence_dir=evidence, manifest_path=manifest, manifest=record_manifest,
        )
    except BaseException:
        if stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)
        if not database.exists() and evidence.exists():
            shutil.rmtree(evidence, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Bridge the original real candidate proposal into a fresh formal handoff DB",
    )
    parser.add_argument("--source-dir", type=Path, required=True,
                        help="original live_candidate_proposal directory (read-only)")
    parser.add_argument("--output-database", type=Path, required=True,
                        help="new formal handoff SQLite path; defaults evidence next to it")
    parser.add_argument("--manifest", type=Path, default=None)
    args = parser.parse_args(argv)
    result = import_candidate_proposal(
        args.source_dir, output_database=args.output_database, manifest_path=args.manifest,
    )
    print(json.dumps({
        "created": result.created, "proposal_ref": result.proposal_ref,
        "database": str(result.database), "evidence_dir": str(result.evidence_dir),
        "manifest_path": str(result.manifest_path),
        "evidence_count": len(result.manifest["formal"]["evidence"]),
        "payload_sha256": result.manifest["payload_sha256"],
    }, ensure_ascii=False, indent=2))
    return 0


__all__ = ["CandidateHandoffError", "CandidateImportResult", "import_candidate_proposal", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
