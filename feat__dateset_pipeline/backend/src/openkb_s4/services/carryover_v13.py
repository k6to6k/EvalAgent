"""Project genuine single-review records into one seat of the new workflow."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import select

from ..domain import v13
from ..domain.errors import DomainError
from ..models_v13 import (
    V13Assignment,
    V13Batch,
    V13Draft,
    V13Import,
    V13QualityAction,
    V13Revision,
    V13Submission,
    V13Unit,
)
from ..security import ApiError, Db
from .content_store import ContentStore
from .workflow_v13 import current_submissions, split_unit


def read_carryover(imported: V13Import, store: ContentStore) -> dict[str, Any]:
    if not imported.carryover_ref:
        return {}
    result: dict[str, Any] = store.read_json(imported.carryover_ref)
    return result


async def eligible_primary(
    db: Db, store: ContentStore, imported: V13Import, units: Sequence[V13Unit]
) -> dict[str, Any]:
    by_index = {unit.id: unit for unit in units}
    rows = list(
        await db.scalars(
            select(V13Assignment)
            .join(V13Batch)
            .where(
                V13Batch.import_id == imported.id,
                V13Batch.workflow_kind == "VERIFICATION",
                V13Batch.state.notin_(["CANCELLED", "SUPERSEDED", "RETURNED_TO_S2"]),
                V13Assignment.active.is_(True),
                V13Assignment.phase == "REVIEW",
                V13Assignment.status == "SEALED",
            )
        )
    )
    submissions = {
        (row.assignment_id, row.phase): row
        for row in await db.scalars(current_submissions([a.id for a in rows]))
    }
    plans = {
        row.id: row
        for row in await db.scalars(
            select(V13Batch).where(V13Batch.id.in_({a.batch_id for a in rows}))
        )
    }
    result = {}
    for assignment in rows:
        unit, plan = by_index[assignment.unit_index_id], plans[assignment.batch_id]
        independent = submissions.get((assignment.id, "BLIND"))
        review = submissions.get((assignment.id, "REVIEW"))
        if not independent or not review or unit.content_revision != assignment.content_revision:
            continue
        if (
            unit.final_revision
            or plan.profile_revision_id
            or plan.profile_version != "s4-v1.3"
            or plan.manual_version != "manual-v1.3"
        ):
            continue
        source = store.read_json(unit.source_ref)
        if {
            **store.read_json(assignment.material_ref),
            **store.read_json(assignment.gold_ref),
        } != source:
            # Split views can omit default fields. Bind the original material and gold themselves.
            material, gold = split_unit(source)
            if material != store.read_json(assignment.material_ref) or gold != store.read_json(
                assignment.gold_ref
            ):
                continue
        try:
            v13.validate_review(source, store.read_json(review.payload_ref), full_dual=True)
        except DomainError:
            continue
        result[unit.unit_id] = {
            "assignment_id": assignment.id,
            "user_id": assignment.user_id,
            "dataset": unit.dataset,
            "content_revision": assignment.content_revision,
            "blind_id": independent.id,
            "review_id": review.id,
            "blind_ref": independent.payload_ref,
            "review_ref": review.payload_ref,
        }
    return result


async def promote_primary(
    db: Db, store: ContentStore, imported: V13Import, units: Sequence[V13Unit]
) -> dict[str, Any]:
    if any(unit.final_revision for unit in units) or await db.scalar(
        select(V13Revision.id)
        .where(
            V13Revision.unit_index_id.in_([u.id for u in units]),
            V13Revision.status == "PENDING",
        )
        .limit(1)
    ):
        raise ApiError(409, "LEGACY_REVISION_PENDING", "本批已有修订或复验，须先核对最终版本再接续")
    plans = list(
        await db.scalars(
            select(V13Batch).where(
                V13Batch.import_id == imported.id,
                V13Batch.state.notin_(["CANCELLED", "SUPERSEDED"]),
            )
        )
    )
    if imported.status == "RETURNED_TO_S2":
        returned = [plan for plan in plans if plan.state == "RETURNED_TO_S2"]
        actions = list(
            await db.scalars(
                select(V13QualityAction).where(
                    V13QualityAction.batch_id.in_([plan.id for plan in plans]),
                    V13QualityAction.kind.in_(["RETURN_TO_S2", "S2_ACK"]),
                )
            )
        )
        if (
            imported.s2_receipt_ref
            or not returned
            or any(plan.workflow_kind != "OBSERVATION" or not plan.quality_ref for plan in returned)
            or not actions
            or any(
                row.kind == "S2_ACK"
                or row.batch_id not in {plan.id for plan in returned}
                or not store.read_json(row.record_ref).get("original_quality_ref")
                for row in actions
            )
            or await db.scalar(
                select(V13Import.id).where(V13Import.parent_import_id == imported.id).limit(1)
            )
        ):
            raise ApiError(
                409, "LEGACY_SOURCE_CLOSED", "已进入真实退回或接续流程的原批须通过关联新来源继续"
            )
    eligible = await eligible_primary(db, store, imported, units)
    imported.carryover_ref = store.put_json(
        {
            "retained": eligible,
            "source_revision": imported.source_revision,
            "source_status": imported.status,
            "retired_batch_ids": [plan.id for plan in plans],
        }
    )
    imported.full_dual = True
    imported.status = "WAITING_VERIFICATION"
    for plan in plans:
        plan.state = "SUPERSEDED"
    for row in await db.scalars(
        select(V13Assignment).where(
            V13Assignment.batch_id.in_([plan.id for plan in plans]),
            V13Assignment.active.is_(True),
        )
    ):
        row.active = False
    return {"retained": len(eligible), "total": len(units), "retired_plans": len(plans)}


async def copy_primary(db: Db, prior: dict[str, Any], destination: V13Assignment) -> None:
    for phase in ("BLIND", "REVIEW"):
        source = await db.get(V13Submission, prior[phase.lower() + "_id"])
        if (
            source is None
            or source.assignment_id != prior["assignment_id"]
            or source.payload_ref != prior[phase.lower() + "_ref"]
        ):
            raise ApiError(409, "CARRYOVER_SOURCE_CHANGED", "原单人核实记录已变化，须复查")
        db.add(
            V13Submission(
                assignment_id=destination.id,
                phase=phase,
                payload_ref=source.payload_ref,
                payload_hash=source.payload_hash,
                idempotency_key="carryover-" + source.id,
                version=1,
                created_at=source.created_at,
            )
        )


async def original_assignments(
    db: Db, store: ContentStore, imported: V13Import, units: Sequence[V13Unit]
) -> dict[str, dict[str, Any]]:
    """Recover original ownership, including incomplete and superseded work."""
    by_index = {unit.id: unit for unit in units}
    batches = list(
        await db.scalars(
            select(V13Batch)
            .where(
                V13Batch.import_id == imported.id,
                V13Batch.workflow_kind == "VERIFICATION",
                V13Batch.state != "CANCELLED",
            )
            .order_by(V13Batch.round.desc())
        )
    )
    if not batches:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for plan in batches:
        for assignment in await db.scalars(
            select(V13Assignment)
            .where(V13Assignment.batch_id == plan.id)
            .order_by(V13Assignment.created_at.desc())
        ):
            unit = by_index.get(assignment.unit_index_id)
            if (
                not unit
                or unit.unit_id in result
                or assignment.content_revision != unit.content_revision
            ):
                continue
            submissions = {
                s.phase: s for s in await db.scalars(current_submissions([assignment.id]))
            }
            drafts = {
                d.phase: d
                for d in await db.scalars(
                    select(V13Draft).where(V13Draft.assignment_id == assignment.id)
                )
            }
            result[unit.unit_id] = {
                "assignment_id": assignment.id,
                "user_id": assignment.user_id,
                "dataset": unit.dataset,
                "content_revision": assignment.content_revision,
                "phase": assignment.phase,
                "status": assignment.status,
                "blind_id": submissions["BLIND"].id if "BLIND" in submissions else None,
                "blind_ref": submissions["BLIND"].payload_ref if "BLIND" in submissions else None,
                "review_id": submissions["REVIEW"].id if "REVIEW" in submissions else None,
                "review_ref": submissions["REVIEW"].payload_ref
                if "REVIEW" in submissions
                else None,
                "blind_draft_ref": drafts["BLIND"].payload_ref if "BLIND" in drafts else None,
                "review_draft_ref": drafts["REVIEW"].payload_ref if "REVIEW" in drafts else None,
            }
    return result


async def restore_incomplete(
    db: Db, store: ContentStore, prior: dict[str, Any], destination: V13Assignment
) -> None:
    if prior.get("blind_id"):
        original = await db.get(V13Submission, prior["blind_id"])
        if (
            not original
            or original.assignment_id != prior["assignment_id"]
            or original.payload_ref != prior["blind_ref"]
        ):
            raise ApiError(409, "CARRYOVER_SOURCE_CHANGED", "原独立判断记录已变化")
        db.add(
            V13Submission(
                assignment_id=destination.id,
                phase="BLIND",
                payload_ref=original.payload_ref,
                payload_hash=original.payload_hash,
                idempotency_key="carryover-" + original.id,
                version=1,
                created_at=original.created_at,
            )
        )
        destination.phase, destination.status = "REVIEW", "OPEN"
    else:
        ref = prior.get("blind_draft_ref")
        if ref:
            db.add(
                V13Draft(assignment_id=destination.id, phase="BLIND", version=1, payload_ref=ref)
            )
