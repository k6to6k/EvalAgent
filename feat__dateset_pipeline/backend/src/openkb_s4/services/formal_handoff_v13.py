"""Provenance for formal S4→S5 snapshots and historical returns."""
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain.contracts import canonical_sha256
from ..domain.v13 import DUAL_GATE, observation_result
from ..models_v13 import (
    V13Batch,
    V13Import,
    V13Issue,
    V13QualityAction,
    V13Revision,
    V13Unit,
    V13Verification,
)
from ..security import ApiError
from .content_store import ContentStore
from .s2_continuation_v13 import continuation_actions, continuation_view, final_revision, s2_receipt


def check_handoff_ready(report: dict[str, Any]) -> None:
    if not report["content_ready"]:
        reasons = "、".join(report["content_blockers"])
        raise ApiError(409, "VERIFICATION_EVIDENCE_INCOMPLETE", "当前批次不能出包：" + reasons)


async def formal_s3_evidence(db: AsyncSession, store: ContentStore, imported: V13Import,
                             supplemental_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    sources = [imported]
    for source_id in sorted(set(supplemental_ids) - {imported.id}):
        source = await db.get(V13Import, source_id)
        if source is None or source.mode != "formal" or source.status == "RETURNED_TO_S2":
            raise ApiError(409, "S3_REVALIDATION_SOURCE_INVALID", "补充来源须为有效的 S3 正式批次")
        sources.append(source)
    targets = (await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id)
                                .order_by(V13Unit.unit_id))).all()
    wanted = {target.unit_id: target.final_revision or target.content_revision for target in targets}
    from .gold_decisions import signed_grade_change
    from .workflow_v13 import current_verification_records

    changes = {}
    revised = [u for u in targets if imported.full_dual and u.final_revision]
    if revised:
        records = await current_verification_records(db, store, revised)
        for unit in revised:
            decision = signed_grade_change(store, unit, records.get(unit.id))
            if decision:
                changes[unit.unit_id] = decision
    result: dict[str, dict[str, Any]] = {}
    fallback: dict[str, dict[str, Any]] = {}
    for source in sources:
        envelope = store.read_json(source.source_ref)
        report = envelope.get("s3_report")
        if not report:
            continue
        report_ref = store.put_json(report)
        candidates = {unit["unit_id"]: unit for unit in envelope["units"]}
        for entry in report["unit_results"]:
            unit_id = entry["unit_id"]
            candidate = candidates.get(unit_id)
            if unit_id not in wanted or unit_id in result or not candidate or entry["status"] != "PASS":
                continue
            revision = canonical_sha256(candidate)
            change = changes.get(unit_id)
            original = source.id == imported.id and change and revision == change["content_revision"]
            if revision != wanted[unit_id] and not original:
                continue
            if entry.get("content_sha256") and entry["content_sha256"] != revision:
                continue
            evidence = {
                "content_revision": revision, "source_import_id": source.id,
                "source_batch_id": source.batch_id, "source_revision": source.source_revision,
                "s3_report_ref": report_ref, "source_sha256": source.content_hash,
                "unit_result": entry, "unit_result_sha256": canonical_sha256(entry),
            }
            if original:
                fallback[unit_id] = {**evidence, "s4_grade_decision": change}
            else:
                result[unit_id] = evidence
    # Prefer exact PASS when reopening historical snapshots with supplemental evidence.
    result = {**fallback, **result}
    missing = sorted(set(wanted) - set(result))
    if missing:
        raise ApiError(409, "S3_FINAL_REVISION_EVIDENCE_REQUIRED",
                       "最终修订缺少可对应的 S3 逐题 PASS 证据：" + "、".join(missing[:10]) +
                       (f"（共 {len(missing)} 题）" if len(missing) > 10 else ""))
    return result


def frozen_pairs(quality: dict[str, Any]) -> list[dict[str, Any]]:
    left, right = quality["vectors"]["a"], quality["vectors"]["b"]
    offset = 0
    result = []
    for pair in quality["pairs"]:
        end = offset + len(pair["point_keys"])
        result.append({**pair, "labels_a": left[offset:end], "labels_b": right[offset:end]})
        offset = end
    if offset != len(left) or offset != len(right) or len(result) != quality["pair_count"]:
        raise ValueError("Frozen A/B labels and scope differ")
    version = quality.get("algorithm_version")
    if version in {DUAL_GATE, "cohen-original-points.v13"}:
        expected = observation_result(left, right, full_dual=version == DUAL_GATE)
        if any(quality.get(key) != value for key, value in expected.items()):
            raise ValueError("Frozen A/B statistic does not reproduce")
    elif version is not None:
        raise ValueError("Unknown agreement algorithm")
    return result


def batch_identity(imported: V13Import, store: ContentStore) -> dict[str, Any]:
    source = store.read_json(imported.source_ref)
    manifest = source.get("source_manifest") or {}
    receipt = s2_receipt(store, imported) or {}
    return {
        "business_batch_id": imported.batch_id, "import_id": imported.id,
        "source_revision": imported.source_revision, "source_sha256": imported.content_hash,
        "source_ref": imported.source_ref, "source_manifest": manifest,
        "s2_batch_id": receipt.get("s2_batch_id", manifest.get("s2_batch_id")),
        "s2_source_revision": receipt.get("s2_source_revision", manifest.get("s2_source_revision")),
        "parent_import_id": imported.parent_import_id,
    }


async def revision_evidence(db: AsyncSession, store: ContentStore, units: Sequence[V13Unit]) -> list[dict[str, Any]]:
    by_id = {unit.id: unit for unit in units}
    revisions = (await db.scalars(select(V13Revision)
        .where(V13Revision.unit_index_id.in_(list(by_id)))
        .order_by(V13Revision.created_at, V13Revision.id))).all()
    return [{
        "kind": "GOLD_REVISION", "revision_id": row.id, "unit_id": by_id[row.unit_index_id].unit_id,
        "unit_index_id": row.unit_index_id, "from_revision": row.source_revision,
        "to_revision": row.candidate_ref["sha256"], "status": row.status,
        "proposer_id": row.proposer_id, "verifier_id": row.verifier_id,
        "reason": store.read_json(row.record_ref)["reason"],
        "record_ref": row.record_ref, "candidate_ref": row.candidate_ref,
        "verification_ref": row.verification_ref, "recorded_at": row.created_at.isoformat(),
    } for row in revisions]


async def material_issue_evidence(db: AsyncSession, store: ContentStore,
                                  units: Sequence[V13Unit]) -> list[dict[str, Any]]:
    by_id = {unit.id: unit for unit in units}
    issues = (await db.scalars(select(V13Issue).where(V13Issue.unit_index_id.in_(by_id))
                              .order_by(V13Issue.created_at, V13Issue.id))).all()
    actions = []
    for issue in issues:
        unit = by_id[issue.unit_index_id]
        opened = store.read_json(issue.record_ref)
        resolution = store.read_json(issue.resolution_ref) if issue.resolution_ref else None
        actions.append({"kind": "MATERIAL_ISSUE", "issue_id": issue.id, "unit_id": unit.unit_id,
                        "unit_index_id": unit.id, "dataset": unit.dataset, "status": issue.status,
                        "source_content_revision": unit.content_revision, "final_content_revision": final_revision(unit),
                        "actor_id": issue.actor_id, "resolver_id": issue.resolver_id, "opened_at": issue.created_at.isoformat(),
                        "opened": opened, "resolution": resolution, "record_ref": issue.record_ref,
                        "resolution_ref": issue.resolution_ref})
    return actions


async def returned_evidence(db: AsyncSession, store: ContentStore, imported: V13Import,
                            report: dict[str, Any], hidden_ids: set[str]) -> dict[str, Any]:
    units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id)
                              .order_by(V13Unit.unit_id))).all()
    actions = (await db.execute(select(V13QualityAction, V13Batch)
        .join(V13Batch, V13Batch.id == V13QualityAction.batch_id)
        .where(V13Batch.import_id == imported.id)
        .order_by(V13QualityAction.created_at, V13QualityAction.id))).all()
    disagreements = []
    for observation in report["quality"]:
        for pair in frozen_pairs(observation):
            for point, a, b in zip(pair["point_keys"], pair["labels_a"], pair["labels_b"], strict=True):
                if a != b:
                    disagreements.append({"batch_id": observation["batch_id"], "unit_id": pair["unit_id"],
                                          "content_revision": pair["content_revision"], "point_key": point,
                                          "a": a, "b": b})
    return {"contract_version": "openkb.s4-s5.return-evidence.v1", "status": "RETURNED_TO_S2",
            "batch_identity": batch_identity(imported, store), "report": report,
            "affected_units": [{"unit_id": unit.unit_id, "dataset": unit.dataset,
                                "source_content_revision": unit.content_revision,
                                "final_content_revision": unit.final_revision or unit.content_revision}
                               for unit in units],
            "disagreements": disagreements,
            "quality_actions": [
                {**store.read_json(row.record_ref), "id": row.id, "kind": row.kind, "batch_id": batch.id,
                 "actor_id": row.actor_id, "related_batch_id": row.related_batch_id, "record_ref": row.record_ref}
                for row, batch in actions
            ],
            "revisions": await revision_evidence(db, store, units),
            "material_issues": await material_issue_evidence(db, store, units),
            "s2_continuation": await continuation_view(db, store, imported, hidden_ids)}


async def handoff_actions(db: AsyncSession, store: ContentStore, imported: V13Import,
                          units: Sequence[V13Unit], *, extended_evidence: bool = True,
                          s3_evidence: dict[str, dict[str, Any]] | None = None,
                          verification_records: dict[str, V13Verification] | None = None) -> list[dict[str, Any]]:
    rows = (await db.execute(select(V13QualityAction, V13Batch)
        .join(V13Batch, V13Batch.id == V13QualityAction.batch_id)
        .where(V13Batch.import_id == imported.id, V13QualityAction.kind != "PAIR_COMPARED"))).all()
    if imported.carryover_ref:
        from ..domain.v13 import DUAL_GATE

        rows = [record for record in rows if record[1].workflow_kind != "OBSERVATION"
                or record[1].sample_ledger.get("algorithm_version") == DUAL_GATE]
    if imported.mode == "demo":
        return [store.read_json(row.record_ref) for row, _ in rows]
    batch_ids = select(V13Batch.id).where(V13Batch.import_id == imported.id)
    previous_acks = (await db.execute(select(V13QualityAction, V13Batch)
        .join(V13Batch, V13Batch.id == V13QualityAction.batch_id)
        .join(V13Import, V13Import.id == V13Batch.import_id)
        .where(V13QualityAction.kind == "S2_ACK", V13QualityAction.related_batch_id.in_(batch_ids),
               V13Import.id != imported.id, V13Import.status == "RETURNED_TO_S2"))).all()
    actions = [
        {**store.read_json(row.record_ref), "kind": row.kind, "batch_id": batch.id,
         "action_id": row.id, "actor_id": row.actor_id, "recorded_at": row.created_at.isoformat(),
         "state": batch.state, "source_import_id": batch.import_id,
         "record_ref": row.record_ref, "related_batch_id": row.related_batch_id,
         **({"affected_unit_ids": [unit.unit_id for unit in units]} if row.kind == "RETURN_TO_S2" else {})}
        for row, batch in [*rows, *previous_acks]
    ]
    actions.extend(await revision_evidence(db, store, units))
    if extended_evidence:
        actions.extend(await material_issue_evidence(db, store, units))
        actions.extend(await continuation_actions(db, store, imported, units, s3_evidence or {}, verification_records or {}))
    return actions
