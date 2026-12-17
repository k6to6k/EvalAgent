"""Frozen agreement adjudication and calibration before a replacement round."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models_v13 import V13Batch, V13QualityAction
from ..security import ApiError
from .content_store import ContentStore

RELABEL_ACTIONS = frozenset({"CONSTANT_RATER_REVIEW", "ARBITRATE_RELABEL"})
RELABEL_EVENTS = ("RELABEL_ASSIGNED", "RELABEL_INITIAL", "RELABEL_DECIDED", "RELABEL_CALIBRATED")


def relabel_required(batch: V13Batch, store: ContentStore) -> bool:
    return bool(
        batch.quality_ref
        and batch.state == "OBSERVED"
        and store.read_json(batch.quality_ref)["action"] in RELABEL_ACTIONS
    )


async def relabel_state(db: AsyncSession, store: ContentStore, batch: V13Batch) -> dict[str, Any]:
    events: dict[str, Any] = {}
    rows = await db.scalars(
        select(V13QualityAction)
        .where(V13QualityAction.batch_id == batch.id, V13QualityAction.kind.in_(RELABEL_EVENTS))
        .order_by(V13QualityAction.created_at, V13QualityAction.id)
    )
    for row in rows:
        entry = store.read_json(row.record_ref)
        if entry["quality_ref"] != batch.quality_ref:
            continue
        if row.kind == "RELABEL_ASSIGNED":
            events.clear()
        events[row.kind] = {**entry, "id": row.id}
    return events


async def require_calibrated_round(
    db: AsyncSession, store: ContentStore, batch: V13Batch, manual_version: str
) -> dict[str, str]:
    events = await relabel_state(db, store, batch)
    ruling = events.get("RELABEL_DECIDED", {})
    calibration = events.get("RELABEL_CALIBRATED", {})
    if ruling.get("outcome") != "RELABEL" or calibration.get("ruling_id") != ruling.get("id"):
        raise ApiError(
            409, "RELABEL_CALIBRATION_REQUIRED", "先由独立专家封存重标裁决，再由运营登记口径校准"
        )
    if calibration.get("manual_version") != manual_version:
        raise ApiError(409, "RELABEL_MANUAL_MISMATCH", "新轮须使用校准记录对应的手册版本")
    return {"ruling_id": ruling["id"], "calibration_id": calibration["id"]}
