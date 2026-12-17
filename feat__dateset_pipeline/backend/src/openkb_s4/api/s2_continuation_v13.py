"""Operator records for connecting an S2 receipt to a repaired batch."""

from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import StringConstraints
from sqlalchemy import select

from ..models import now
from ..models_v13 import V13Exposure, V13Import, V13Unit
from ..schemas import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.s2_continuation_v13 import (
    continuation_view,
    final_revision,
    import_units,
    s2_receipt,
)
from ..services.workflow_v13 import (
    business_access,
    get_import,
    handoff_locked,
    hidden_import_ids,
    mark_exposure,
    store_for,
)
from .v13 import lock_operator_exposure

router = APIRouter()
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
EvidenceReference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RevisionDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class S2ReceiptInput(StrictModel):
    s2_batch_id: Identifier
    s2_source_revision: Identifier
    receipt_ref: EvidenceReference
    receipt_sha256: RevisionDigest | None = None


class S2ComparisonInput(StrictModel):
    previous_unit_id: Identifier
    from_revision: RevisionDigest
    to_revision: RevisionDigest
    change_summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    s3_evidence_ref: EvidenceReference | None = None
    s4_evidence_ref: EvidenceReference | None = None


def require_returned(original: V13Import) -> None:
    if original.status != "RETURNED_TO_S2":
        raise ApiError(409, "S2_RETURN_REQUIRED", "仅已退回 S2 的批次可以登记接收与修回接续")


async def linked_original(db: Db, actor: Actor, successor: V13Import) -> V13Import:
    await business_access(db, actor, successor.id)
    if not successor.parent_import_id:
        raise ApiError(409, "S2_PARENT_REQUIRED", "请先把修回批次关联到原退回批次")
    original = await get_import(db, successor.parent_import_id)
    await business_access(db, actor, original.id)
    require_returned(original)
    return original


@router.get("/imports/{import_id}/s2-continuation")
async def read_continuation(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    original = await get_import(db, import_id)
    hidden = await hidden_import_ids(db, actor)
    if original.id in hidden:
        await business_access(db, actor, original.id)
    require_returned(original)
    return await continuation_view(db, store_for(request), original, hidden)


@router.put("/imports/{import_id}/s2-receipt")
async def save_s2_receipt(import_id: str, body: S2ReceiptInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    original = await get_import(db, import_id, lock=True)
    await business_access(db, actor, original.id)
    require_returned(original)
    store = store_for(request)
    payload = body.model_dump(exclude_none=True)
    existing = s2_receipt(store, original)
    if existing and {key: existing[key] for key in S2ReceiptInput.model_fields if key in existing} == payload:
        return existing
    if await db.scalar(select(V13Import.id).where(V13Import.parent_import_id == original.id).limit(1)):
        raise ApiError(409, "S2_RECEIPT_LINKED", "已有修回批次引用这份接收凭证，原凭证已冻结")
    previous_ref = original.s2_receipt_ref
    record = {**payload, "recorded_at": now().isoformat(), "recorded_by": actor.id}
    original.s2_receipt_ref = store.put_json(record)
    audit(db, request, actor.id, "V13_S2_RECEIPT_RECORDED", original.id,
          {"record_ref": original.s2_receipt_ref, "previous_ref": previous_ref})
    return record


@router.put("/imports/{import_id}/s2-successors/{successor_id}")
async def link_s2_successor(import_id: str, successor_id: str, request: Request, actor: Actor, db: Db) -> dict[str, str]:
    require_role(actor, "lead")
    if import_id == successor_id:
        raise ApiError(422, "S2_SUCCESSOR_INVALID", "修回批次须为一条独立的新接入记录")
    locked = {key: await get_import(db, key, lock=True) for key in sorted((import_id, successor_id))}
    original, successor = locked[import_id], locked[successor_id]
    for item in (original, successor):
        await business_access(db, actor, item.id)
    require_returned(original)
    if not original.s2_receipt_ref:
        raise ApiError(409, "S2_RECEIPT_REQUIRED", "先登记 S2 接收批次、修订和凭证")
    result = {"original_import_id": original.id, "successor_import_id": successor.id}
    if successor.parent_import_id == original.id:
        return result
    if successor.parent_import_id:
        raise ApiError(409, "S2_SUCCESSOR_ALREADY_LINKED", "该新批次已关联另一条原退回记录")
    if (successor.status == "RETURNED_TO_S2" or successor.mode != original.mode
            or successor.created_at <= original.created_at):
        raise ApiError(422, "S2_SUCCESSOR_INVALID", "请选择同模式、晚于原接入且未退回的新批次")
    if await handoff_locked(db, successor.id):
        raise ApiError(409, "HANDOFF_LOCKED", "修回批次已进入交接，不能改写接续关系")
    successor.parent_import_id = original.id
    audit(db, request, actor.id, "V13_S2_SUCCESSOR_LINKED", successor.id,
          {"original_import_id": original.id, "receipt_ref": original.s2_receipt_ref})
    return result


@router.get("/imports/{import_id}/s2-version-comparisons")
async def read_s2_comparisons(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    successor = await get_import(db, import_id)
    original = await linked_original(db, actor, successor)
    await lock_operator_exposure(db, actor, successor.id)
    await business_access(db, actor, original.id)
    old_units = await import_units(db, original.id)
    new_units = await import_units(db, successor.id)
    store = store_for(request)
    comparisons = {unit.id: store.read_json(unit.s2_comparison_ref) for unit in new_units if unit.s2_comparison_ref}
    mentioned = comparisons.keys() | {entry["original_unit_index_id"] for entry in comparisons.values()}
    keys = {key for unit in (*old_units, *new_units) if unit.id in mentioned for key in unit.family_keys}
    if keys:
        recorded = set(await db.scalars(select(V13Exposure.family_key).where(
            V13Exposure.person_id == actor.person_id, V13Exposure.family_key.in_(keys),
        )))
        db.add_all(V13Exposure(person_id=actor.person_id, family_key=key, reason="S2_COMPARISON_READ") for key in keys - recorded)
    return {"original_units": [{"unit_id": unit.unit_id, "content_revision": final_revision(unit)} for unit in old_units],
            "items": [{"unit_index_id": unit.id, "unit_id": unit.unit_id, "content_revision": final_revision(unit),
                       "comparison": comparisons.get(unit.id)}
                      for unit in new_units]}


@router.put("/imports/{import_id}/s2-version-comparisons/{unit_index_id}")
async def save_s2_comparison(import_id: str, unit_index_id: str, body: S2ComparisonInput,
                             request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    successor = await get_import(db, import_id, lock=True)
    original = await linked_original(db, actor, successor)
    await lock_operator_exposure(db, actor, successor.id)
    await business_access(db, actor, original.id)
    after = await db.scalar(select(V13Unit).where(V13Unit.id == unit_index_id, V13Unit.import_id == successor.id))
    before = await db.scalar(select(V13Unit).where(
        V13Unit.unit_id == body.previous_unit_id, V13Unit.import_id == original.id,
    ))
    if after is None or before is None or after.dataset != before.dataset:
        raise ApiError(422, "S2_COMPARISON_UNITS_INVALID", "请选择原退回批次和修回批次内同一数据集的题目")
    if body.from_revision != final_revision(before) or body.to_revision != final_revision(after):
        raise ApiError(409, "S2_COMPARISON_REVISION_CONFLICT", "题目最终版本已变化，请刷新后核对版本")
    store = store_for(request)
    payload = body.model_dump(exclude_none=True)
    previous_ref = after.s2_comparison_ref
    if previous_ref:
        existing = dict(store.read_json(previous_ref))
        if {key: existing[key] for key in S2ComparisonInput.model_fields if key in existing} == payload:
            return existing
    if successor.status == "RETURNED_TO_S2" or await handoff_locked(db, successor.id):
        raise ApiError(409, "S2_COMPARISON_LOCKED", "修回批次已退回或进入交接，已登记的对照保留")
    record = {**payload, "original_import_id": original.id, "successor_import_id": successor.id,
              "original_unit_index_id": before.id, "successor_unit_index_id": after.id, "unit_id": after.unit_id,
              "dataset": after.dataset, "content_changed": body.from_revision != body.to_revision,
              "recorded_by": actor.id, "recorded_at": now().isoformat()}
    after.s2_comparison_ref = store.put_json(record)
    mark_exposure(db, actor, before, None, "S2_COMPARISON_RECORDED")
    mark_exposure(db, actor, after, None, "S2_COMPARISON_RECORDED")
    audit(db, request, actor.id, "V13_S2_COMPARISON_RECORDED", after.id,
          {"record_ref": after.s2_comparison_ref, "previous_ref": previous_ref})
    return record
