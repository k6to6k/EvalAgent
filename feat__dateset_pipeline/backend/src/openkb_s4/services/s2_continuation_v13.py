"""Read the frozen receipt and compare a repaired source against its returned parent."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models_v13 import V13Import, V13Unit, V13Verification
from ..security import ApiError
from .content_store import ContentStore


def final_revision(unit: V13Unit) -> str:
    return unit.final_revision or unit.content_revision


def s2_receipt(store: ContentStore, original: V13Import) -> dict[str, Any] | None:
    return dict(store.read_json(original.s2_receipt_ref)) if original.s2_receipt_ref else None


async def import_units(db: AsyncSession, import_id: str) -> Sequence[V13Unit]:
    return (await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id).order_by(V13Unit.unit_id))).all()


async def continuation_view(db: AsyncSession, store: ContentStore, original: V13Import,
                            hidden_ids: set[str]) -> dict[str, Any]:
    rows = (await db.execute(select(V13Import.id, V13Import.batch_id, V13Import.source_revision,
        func.count(V13Unit.id), func.count(V13Unit.s2_comparison_ref))
        .outerjoin(V13Unit, V13Unit.import_id == V13Import.id)
        .where(V13Import.parent_import_id == original.id, V13Import.status != "CANCELLED",
               V13Import.id.notin_(hidden_ids))
        .group_by(V13Import.id).order_by(V13Import.created_at, V13Import.id))).all()
    return {"receipt": s2_receipt(store, original), "successors": [
        {"id": row_id, "batch_id": batch_id, "source_revision": revision,
         "total_units": total, "comparison_count": comparisons}
        for row_id, batch_id, revision, total, comparisons in rows
    ]}


async def continuation_actions(db: AsyncSession, store: ContentStore, imported: V13Import,
                               units: Sequence[V13Unit], s3_evidence: dict[str, dict[str, Any]],
                               verification_records: dict[str, V13Verification]) -> list[dict[str, Any]]:
    if imported.parent_import_id is None:
        return []
    original = await db.get(V13Import, imported.parent_import_id)
    receipt = s2_receipt(store, original) if original else None
    if original is None or original.status != "RETURNED_TO_S2" or receipt is None:
        raise ApiError(409, "S2_RECEIPT_REQUIRED", "修回批次缺少原退回批次的 S2 接收凭证")

    originals = {unit.id: unit for unit in await import_units(db, original.id)}
    actions = [{"kind": "S2_RECEIPT", "original_import_id": original.id, "original_batch_id": original.batch_id,
                "original_source_revision": original.source_revision, "successor_import_id": imported.id,
                "successor_batch_id": imported.batch_id, "successor_source_revision": imported.source_revision,
                **receipt, "record_ref": original.s2_receipt_ref}]
    incomplete = []
    for unit in units:
        entry = store.read_json(unit.s2_comparison_ref) if unit.s2_comparison_ref else {}
        previous = originals.get(entry.get("original_unit_index_id", ""))
        if (previous is None or entry.get("from_revision") != final_revision(previous)
                or entry.get("to_revision") != final_revision(unit)
                or entry.get("successor_unit_index_id") != unit.id):
            incomplete.append(unit.unit_id)
            continue
        s3 = s3_evidence.get(unit.unit_id)
        verification = verification_records.get(unit.id)
        if s3 is None or verification is None:
            raise ApiError(409, "S2_REVALIDATION_REQUIRED", "修回题目缺少最终版本的 S3 或 S4 复验证据")
        actions.append({"kind": "S2_VERSION_COMPARISON", **entry, "record_ref": unit.s2_comparison_ref,
                        "matched_s3_evidence": s3, "matched_s4_verification_ref": verification.record_ref})
    if incomplete:
        raise ApiError(409, "S2_COMPARISON_REQUIRED",
                       "须补齐当前最终版本的 S2 修回逐题对照：" + "、".join(incomplete[:10])
                       + (f"（共 {len(incomplete)} 题）" if len(incomplete) > 10 else ""))
    return actions
