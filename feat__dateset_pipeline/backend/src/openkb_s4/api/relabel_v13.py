"""Independent adjudication of an observed agreement exception."""

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import Field
from sqlalchemy import select

from ..models import User, now
from ..models_v13 import V13Batch, V13QualityAction, V13Unit
from ..schemas_v13 import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.relabel_v13 import relabel_required, relabel_state
from ..services.workflow_v13 import (
    assert_assignment_compatible,
    business_access,
    get_batch,
    get_import,
    mark_exposure,
    split_unit,
    store_for,
)

router = APIRouter()


class RelabelAction(StrictModel):
    action: Literal["ASSIGN", "INITIAL", "DECIDE", "CALIBRATE"]
    reason: str = Field(min_length=1, max_length=6000)
    expert_id: str | None = None
    outcome: Literal["RELABEL", "RETURN_TO_S2", "DEFER"] | None = None
    manual_version: str | None = Field(default=None, max_length=100)
    changes: str | None = Field(default=None, max_length=6000)


async def source_units(db: Db, batch: V13Batch) -> list[V13Unit]:
    return list(
        await db.scalars(
            select(V13Unit)
            .where(
                V13Unit.import_id == batch.import_id,
                V13Unit.unit_id.in_(batch.selected_ids),
            )
            .order_by(V13Unit.unit_id)
        )
    )


@router.get("/batches/{batch_id}/relabel-review")
async def round_review(batch_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    batch = await get_batch(db, batch_id)
    await business_access(db, actor, batch.import_id)
    return await relabel_state(db, store_for(request), batch)


@router.get("/me/relabel-reviews")
async def expert_reviews(request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "arbitrator")
    store = store_for(request)
    assigned = select(V13QualityAction.batch_id).where(V13QualityAction.kind == "RELABEL_ASSIGNED")
    rows = await db.scalars(
        select(V13Batch)
        .where(V13Batch.state == "OBSERVED", V13Batch.id.in_(assigned))
        .order_by(V13Batch.created_at.desc())
    )
    items = []
    for batch in rows:
        if (
            not relabel_required(batch, store)
            or (await get_import(db, batch.import_id)).status == "RETURNED_TO_S2"
        ):
            continue
        events = await relabel_state(db, store, batch)
        assignment = events.get("RELABEL_ASSIGNED", {})
        if assignment.get("expert_id") != actor.id or "RELABEL_DECIDED" in events:
            continue
        await business_access(db, actor, batch.import_id)
        scope = set(assignment["sample_unit_ids"])
        initial = events.get("RELABEL_INITIAL")
        quality = store.read_json(batch.quality_ref or {})
        samples = []
        for unit in await source_units(db, batch):
            if unit.unit_id not in scope:
                continue
            source = store.read_json(unit.source_ref)
            item = {"unit_id": unit.unit_id, "material": split_unit(source)[0]}
            if initial:
                pair = next(pair for pair in quality["pairs"] if pair["unit_id"] == unit.unit_id)
                item.update(
                    gold=source.get("gold"),
                    reviews=[
                        store.read_json(pair["submission_a"]),
                        store.read_json(pair["submission_b"]),
                    ],
                )
            samples.append(item)
        items.append(
            {
                "batch_id": batch.id,
                "dataset": batch.dataset,
                "initial": initial,
                "samples": samples,
                "scope_count": len(batch.selected_ids),
                **({"kappa": quality["kappa"], "action": quality["action"]} if initial else {}),
            }
        )
    return {"items": items}


@router.post("/batches/{batch_id}/relabel-review", status_code=201)
async def record_round_review(
    batch_id: str, body: RelabelAction, request: Request, actor: Actor, db: Db
) -> dict[str, Any]:
    require_role(actor, "lead" if body.action in {"ASSIGN", "CALIBRATE"} else "arbitrator")
    store = store_for(request)
    batch = await get_batch(db, batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    if (
        not relabel_required(batch, store)
        or (await get_import(db, batch.import_id)).status == "RETURNED_TO_S2"
    ):
        raise ApiError(409, "RELABEL_NOT_APPLICABLE", "当前轮无需重标仲裁或来源已退回")
    if not body.reason.strip():
        raise ApiError(422, "RELABEL_REASON_REQUIRED", "请填写处理依据")
    events = await relabel_state(db, store, batch)
    assignment = events.get("RELABEL_ASSIGNED")
    initial = events.get("RELABEL_INITIAL")
    ruling = events.get("RELABEL_DECIDED")
    units = await source_units(db, batch)
    entry: dict[str, Any] = {
        "quality_ref": batch.quality_ref,
        "reason": body.reason.strip(),
        "actor_id": actor.id,
        "person_id": actor.person_id,
        "at": now().isoformat(),
    }
    if body.action == "ASSIGN":
        if ruling and ruling["outcome"] != "DEFER":
            raise ApiError(409, "RELABEL_ALREADY_DECIDED", "重标裁决已封存")
        expert = await db.get(User, body.expert_id) if body.expert_id else None
        if (
            not expert
            or not expert.active
            or "arbitrator" not in expert.roles
            or expert.person_id == actor.person_id
        ):
            raise ApiError(422, "INDEPENDENT_EXPERT", "请选择不同的独立专家")
        if assignment and assignment["expert_id"] == expert.id:
            raise ApiError(409, "RELABEL_ALREADY_ASSIGNED", "该专家已接手，转派时请选择其他人员")
        await assert_assignment_compatible(db, expert, units, "EXPERT")
        await business_access(db, expert, batch.import_id)
        quality = store.read_json(batch.quality_ref or {})

        def sample_order(pair: dict[str, Any]) -> tuple[bool, str]:
            a = store.read_json(pair["submission_a"]).get("point_labels")
            b = store.read_json(pair["submission_b"]).get("point_labels")
            return a == b, str(pair["unit_id"])

        pairs = sorted(quality["pairs"], key=sample_order)
        entry.update(expert_id=expert.id, sample_unit_ids=[pair["unit_id"] for pair in pairs[:3]])
    elif body.action in {"INITIAL", "DECIDE"}:
        if not assignment or assignment["expert_id"] != actor.id:
            raise ApiError(403, "NOT_ASSIGNED", "仅当前受派专家可提交")
        if body.action == "INITIAL":
            if initial:
                raise ApiError(409, "RELABEL_ALREADY_INITIAL", "初判已封存")
            await assert_assignment_compatible(db, actor, units, "EXPERT")
            for unit in units:
                if unit.unit_id in assignment["sample_unit_ids"]:
                    mark_exposure(db, actor, unit, None, "RELABEL_REVIEW")
            entry.update(assignment_id=assignment["id"])
        else:
            if not initial or ruling or not body.outcome:
                raise ApiError(409, "RELABEL_INITIAL_REQUIRED", "先封存独立初判，再提交裁决")
            entry.update(initial_id=initial["id"], outcome=body.outcome)
    else:
        if not ruling or ruling["outcome"] != "RELABEL":
            raise ApiError(409, "RELABEL_RULING_REQUIRED", "请先获得独立专家的重标裁决")
        if (
            not body.manual_version
            or not body.manual_version.strip()
            or not body.changes
            or not body.changes.strip()
        ):
            raise ApiError(422, "CALIBRATION_FIELDS_REQUIRED", "请记录手册版本及具体校准口径")
        entry.update(
            ruling_id=ruling["id"],
            manual_version=body.manual_version.strip(),
            changes=body.changes.strip(),
        )
    kind = {
        "ASSIGN": "RELABEL_ASSIGNED",
        "INITIAL": "RELABEL_INITIAL",
        "DECIDE": "RELABEL_DECIDED",
        "CALIBRATE": "RELABEL_CALIBRATED",
    }[body.action]
    action = V13QualityAction(
        batch_id=batch.id, kind=kind, actor_id=actor.id, record_ref=store.put_json(entry)
    )
    db.add(action)
    await db.flush()
    audit(db, request, actor.id, "V13_" + kind, batch.id, {"action_id": action.id})
    return {"id": action.id, **entry}
