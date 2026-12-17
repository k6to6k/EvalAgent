"""Authenticated v2 exports, controlled downloads and separately attested delivery."""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import Field
from sqlalchemy import func, select

from ..db import lock_scope
from ..domain.contracts import canonical_sha256
from ..models import Job
from ..models_handoff_v13 import V13Delivery, V13Handoff
from ..models_v13 import V13Assignment, V13Batch, V13Import, V13QualityAction, V13Unit
from ..schemas import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.content_store import ContentStore
from ..services.formal_handoff_v13 import (
    check_handoff_ready,
    formal_s3_evidence,
    handoff_actions,
    returned_evidence,
)
from ..services.handoffs_v13 import FILES_V2, FORMAL_INVENTORY_VERSION, verify_package
from ..services.jobs import enqueue

router = APIRouter()


class HandoffCreateV2(StrictModel):
    import_id: str
    s3_revalidation_import_ids: list[str] = Field(default_factory=list, max_length=50)


class DeliveryInputV2(StrictModel):
    idempotency_key: str = Field(min_length=1, max_length=160)
    snapshot_hash: str = Field(pattern="^[0-9a-f]{64}$")
    destination_ref: str = Field(pattern="^receiver:[A-Za-z0-9_.-]{1,150}$")
    evidence_ref: str = Field(pattern="^evidence:[A-Za-z0-9_.-]{1,150}$")
    evidence_sha256: str = Field(pattern="^[0-9a-f]{64}$")


async def _independent(db: Db, actor: Actor, import_id: str, *, lock: bool = False) -> V13Import:
    require_role(actor, "lead", "auditor")
    from ..services.workflow_v13 import business_access, get_import
    imported = await get_import(db, import_id, lock=lock)
    own = await db.scalar(select(V13Assignment.id).join(V13Batch).where(
        V13Batch.import_id == import_id, V13Assignment.user_id == actor.id).limit(1))
    if own:
        raise ApiError(403, "PARTICIPANT_RESTRICTED", "历史参作业人员不能读取受限交接材料")
    await business_access(db, actor, import_id)
    if imported.parent_import_id:
        await business_access(db, actor, imported.parent_import_id)
    return imported


def _store(request: Request) -> ContentStore:
    return ContentStore(request.app.state.settings.data_dir / "controlled")


def _view(item: V13Handoff, store: ContentStore) -> dict[str, Any]:
    manifest = store.read_json(item.manifest_ref)
    external_status = "AWAITING_S5" if manifest["mode"] == "formal" else "NOT_ALIGNED"
    if item.status.startswith("S5_"):
        external_status = item.status
    return {"id": item.id, "import_id": item.import_id, "status": item.status,
            "business_batch_id": manifest.get("business_batch_id"),
            "snapshot_hash": item.snapshot_hash, "manifest": manifest,
            "manifest_sha256": item.manifest_ref["sha256"],
            "mode": manifest["mode"], "external_alignment": manifest["external_alignment"], "external_status": external_status,
            "created_at": item.created_at.isoformat()}


@router.post("/handoffs", status_code=202)
async def create_handoff(body: HandoffCreateV2, request: Request, actor: Actor, db: Db) -> dict[str, str]:
    require_role(actor, "lead")
    imported = await _independent(db, actor, body.import_id, lock=True)
    from .v13 import NEW_IMPORT_FULL_DUAL
    if NEW_IMPORT_FULL_DUAL and not imported.full_dual:
        raise ApiError(409, "LEGACY_UPGRADE_REQUIRED", "旧抽样口径已停止，请先转入全量双标")
    from ..services.workflow_v13 import current_verification_records, import_report
    store = _store(request)
    report = await import_report(db, store, imported)
    check_handoff_ready(report)
    supplemental_ids = sorted(set(body.s3_revalidation_import_ids) - {imported.id})
    s3 = {}
    if imported.mode == "formal":
        for source_id in supplemental_ids:
            await _independent(db, actor, source_id)
        s3 = await formal_s3_evidence(db, store, imported, supplemental_ids)
    elif supplemental_ids:
        raise ApiError(422, "FORMAL_SOURCE_REQUIRED", "S3 补充复验证据仅用于正式出包")
    revisions = (await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id).order_by(V13Unit.id))).all()
    records = await current_verification_records(db, store, revisions)
    actions = (await db.scalars(select(V13QualityAction).join(V13Batch, V13Batch.id == V13QualityAction.batch_id).where(V13Batch.import_id == imported.id).order_by(V13QualityAction.id))).all()
    batches = (await db.scalars(select(V13Batch).where(V13Batch.import_id == imported.id).order_by(V13Batch.id))).all()
    extended = {}
    if imported.mode == "formal":
        evidence = await handoff_actions(db, store, imported, revisions, s3_evidence=s3, verification_records=records)
        extended = {"inventory_version": FORMAL_INVENTORY_VERSION, "evidence_digests": sorted(map(canonical_sha256, evidence))}
    signature = canonical_sha256({"source": imported.content_hash, "report": report,
                                   "revisions": [(row.id, row.final_revision) for row in revisions],
                                   "verification_refs": sorted((key, record.record_ref) for key, record in records.items()),
                                   "action_refs": [(action.id, action.record_ref) for action in actions],
                                   "batch_scope": [(batch.id, batch.state, batch.frozen_hash, batch.quality_ref) for batch in batches],
                                   **extended,
                                   **({"s3_revalidation_import_ids": supplemental_ids, "issuer_id": actor.id,
                                       "mode": "formal"} if imported.mode == "formal" else {})})
    job = await enqueue(db, "EXPORT_V13", "export-v13:" + signature, actor.id,
                        {"import_id": imported.id, "s3_revalidation_import_ids": supplemental_ids})
    audit(db, request, actor.id, "V13_HANDOFF_REQUESTED", imported.id)
    return {"job_id": job.id}


@router.get("/jobs/{job_id}")
async def job_detail(job_id: str, actor: Actor, db: Db) -> dict[str, Any]:
    row = await db.get(Job, job_id)
    if not row or row.creator_id != actor.id:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    return {"id": row.id, "kind": row.kind, "state": row.state, "attempts": row.attempts,
            "result": row.result, "error_code": row.error_code, "error_message": row.error_message}


@router.get("/handoffs")
async def list_handoffs(request: Request, actor: Actor, db: Db,
                       offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    from ..services.workflow_v13 import hidden_import_ids

    require_role(actor, "lead", "auditor")
    participated = select(V13Batch.import_id).join(V13Assignment).where(V13Assignment.user_id == actor.id)
    hidden_successors = select(V13Import.id).where(V13Import.parent_import_id.in_(await hidden_import_ids(db, actor)))
    query = select(V13Handoff).where(V13Handoff.import_id.not_in(participated),
                                    V13Handoff.import_id.not_in(hidden_successors))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await db.scalars(query.order_by(V13Handoff.created_at.desc()).offset(offset).limit(limit))).all()
    return {"items": [{**_view(row, _store(request)), "native_s5": request.app.state.settings.s5_config is None}
                      for row in rows], "total": total or 0}


@router.get("/handoffs/{handoff_id}")
async def handoff_detail(handoff_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    row = await db.get(V13Handoff, handoff_id)
    if not row:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await _independent(db, actor, row.import_id)
    from .receipts_v13 import receipt_history

    return {**_view(row, _store(request)), "native_s5": request.app.state.settings.s5_config is None,
            "receipts": await receipt_history(db, _store(request), handoff_id)}


@router.get("/imports/{import_id}/return-evidence")
async def download_return(import_id: str, request: Request, actor: Actor, db: Db) -> JSONResponse:
    from ..services.workflow_v13 import hidden_import_ids, import_report, mark_exposure
    from .v13 import lock_operator_exposure

    imported = await _independent(db, actor, import_id)
    if imported.status != "RETURNED_TO_S2":
        raise ApiError(409, "RETURN_EVIDENCE_NOT_AVAILABLE", "仅退回 S2 的批次有独立退回记录")
    await lock_operator_exposure(db, actor, import_id)
    store = _store(request)
    evidence = await returned_evidence(db, store, imported, await import_report(db, store, imported),
                                      await hidden_import_ids(db, actor))
    for unit in await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id)):
        mark_exposure(db, actor, unit, None, "RETURN_EVIDENCE_DOWNLOAD")
    audit(db, request, actor.id, "V13_RETURN_EVIDENCE_DOWNLOADED", imported.id)
    return JSONResponse(content=evidence, headers={
        "Content-Disposition": f'attachment; filename="s4-return-{imported.id}.json"',
        "Cache-Control": "no-store",
    })


@router.get("/imports/{import_id}/revised-units.jsonl", response_class=Response)
async def revised_units(import_id: str, request: Request, actor: Actor, db: Db) -> Response:
    """Only verified S4 revisions for a new S3 check. This is not an S5 snapshot."""
    from ..services.workflow_v13 import (
        assert_review_visible,
        current_verification_records,
        mark_exposure,
    )

    imported = await _independent(db, actor, import_id, lock=True)
    if imported.status in {"RETURNED_TO_S2", "CANCELLED"}:
        raise ApiError(409, "SOURCE_CLOSED", "已关闭来源不能用于复验")
    units = list(await db.scalars(select(V13Unit).where(
        V13Unit.import_id == import_id, V13Unit.final_revision.is_not(None)).order_by(V13Unit.unit_id)))
    store = _store(request)
    from ..services.gold_decisions import signed_grade_change

    records = await current_verification_records(db, store, units)
    lines = []
    for unit in units:
        if unit.id not in records or not unit.final_ref:
            continue
        await assert_review_visible(db, actor, unit)
        if imported.full_dual and signed_grade_change(store, unit, records[unit.id]):
            continue
        value = store.read_json(unit.final_ref)
        if canonical_sha256(value) != unit.final_revision:
            raise ApiError(409, "REVISION_MISMATCH", "修订摘要不一致")
        lines.append(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        mark_exposure(db, actor, unit, None, "S3_REVISION_DOWNLOAD")
    if not lines:
        raise ApiError(409, "NO_VERIFIED_REVISIONS", "暂无需送 S3 复验的已签署修订")
    audit(db, request, actor.id, "V13_S3_RECHECK_DOWNLOAD", import_id, {"count": len(lines)})
    return Response("\n".join(lines) + "\n", media_type="application/x-ndjson", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="s4-for-s3-{import_id}.jsonl"',
    })


@router.get("/handoffs/{handoff_id}/archive.zip", response_class=Response)
async def archive(handoff_id: str, request: Request, actor: Actor, db: Db) -> Response:
    """Package only the public inventory of the current, validated snapshot."""
    from ..services.workflow_v13 import assert_review_visible, mark_exposure

    row = await db.get(V13Handoff, handoff_id)
    if not row:
        raise ApiError(404, "NOT_FOUND", "交接快照不存在")
    imported = await _independent(db, actor, row.import_id, lock=True)
    scope = [imported.id] + ([imported.parent_import_id] if imported.parent_import_id else [])
    units = list(await db.scalars(select(V13Unit).where(V13Unit.import_id.in_(scope))))
    for unit in units:
        await assert_review_visible(db, actor, unit)
    store = _store(request)
    directory = request.app.state.settings.data_dir / "exports-v13" / row.id
    manifest = store.read_json(row.manifest_ref)
    buffer = BytesIO()
    try:
        verify_package(directory, manifest)
        await assert_current_snapshot(db, store, row, directory, formal=imported.mode == "formal")
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as package:
            for name in sorted(FILES_V2 | {"s4_handoff_manifest.json"}):
                package.write(directory / name, arcname=name)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ApiError(409, "V13_PACKAGE_INVALID", "交接材料或清单校验失败，请检查快照") from exc
    for unit in units:
        mark_exposure(db, actor, unit, None, "HANDOFF_DOWNLOAD")
    audit(db, request, actor.id, "V13_HANDOFF_DOWNLOADED", row.id, {"filename": "archive.zip"})
    return Response(buffer.getvalue(), media_type="application/zip", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="S4-S5-{imported.mode}-{row.id}.zip"',
    })


@router.get("/handoffs/{handoff_id}/files/{filename}")
async def download(handoff_id: str, filename: str, request: Request, actor: Actor, db: Db) -> FileResponse:
    row = await db.get(V13Handoff, handoff_id)
    if not row or filename not in FILES_V2 | {"s4_handoff_manifest.json"}:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    imported = await _independent(db, actor, row.import_id)
    from ..services.workflow_v13 import assert_review_visible, mark_exposure
    scope = [imported.id] + ([imported.parent_import_id] if imported.parent_import_id else [])
    units = (await db.scalars(select(V13Unit).where(V13Unit.import_id.in_(scope)))).all()
    for unit in units:
        await assert_review_visible(db, actor, unit)
    manifest = _store(request).read_json(row.manifest_ref)
    directory = request.app.state.settings.data_dir / "exports-v13" / row.id
    try:
        verify_package(directory, manifest)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ApiError(409, "V13_PACKAGE_INVALID", "交接文件摘要或集合核对失败") from exc
    # Reading an export is a sensitive source-family exposure, including for a
    # lead who is eligible to annotate a future source-related batch.
    for unit in units:
        mark_exposure(db, actor, unit, None, "HANDOFF_DOWNLOAD")
    audit(db, request, actor.id, "V13_HANDOFF_DOWNLOADED", row.id, {"filename": filename})
    return FileResponse(directory / filename, filename=filename)


@router.get("/handoffs/{handoff_id}/evidence/{sha256}")
async def download_evidence(handoff_id: str, sha256: str, request: Request, actor: Actor, db: Db) -> Response:
    from ..services.workflow_v13 import business_access, mark_exposure
    from .v13 import lock_operator_exposure

    row = await db.get(V13Handoff, handoff_id)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    imported = await _independent(db, actor, row.import_id)
    await lock_operator_exposure(db, actor, row.import_id)
    if imported.parent_import_id:
        await business_access(db, actor, imported.parent_import_id)
    store = _store(request)
    root = store.read_json(row.manifest_ref).get("verified_evidence_ref")
    if not root:
        raise ApiError(404, "NOT_FOUND", "该过程包没有受控证据索引")
    evidence = store.read_json(root)
    refs = [root]
    for record in evidence["verified"]:
        refs.extend((record["verification_ref"], record["review_ref"], record["s3_evidence"]["s3_report_ref"]))
    for pair in evidence["observations"]:
        refs.extend((pair["submission_a"], pair["submission_b"], pair["quality_ref"]))
    for action in evidence["actions"]:
        refs.extend(action[key] for key in ("record_ref", "candidate_ref", "verification_ref", "resolution_ref")
                    if action.get(key))
    for profile in evidence.get("specialized_profiles", []):
        refs.extend(profile[key] for key in ("profile_snapshot_ref", "profile_approval_ref", "manual_ref", "vocabulary_ref"))
    ref = next((item for item in refs if item["sha256"] == sha256), None)
    if ref is None:
        raise ApiError(404, "NOT_FOUND", "证据未绑定此交接包")
    value = store.read_json(ref)
    scope = [imported.id] + ([imported.parent_import_id] if imported.parent_import_id else [])
    for unit in await db.scalars(select(V13Unit).where(V13Unit.import_id.in_(scope))):
        mark_exposure(db, actor, unit, None, "HANDOFF_EVIDENCE_DOWNLOAD")
    audit(db, request, actor.id, "V13_HANDOFF_EVIDENCE_DOWNLOADED", row.id, {"sha256": sha256})
    return Response(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    media_type="application/json", headers={"Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{sha256}.json"'})


async def assert_current_snapshot(db: Db, store: ContentStore, row: V13Handoff, directory: Path, *,
                                  formal: bool) -> None:
    from ..services.workflow_v13 import current_verification_records, get_import, import_report

    imported = await get_import(db, row.import_id, lock=True)
    report = await import_report(db, store, imported)
    if not report["content_ready"]:
        raise ApiError(409, "DELIVERY_SCOPE_NO_LONGER_READY", "批次存在退回、未决问题或未完成核实")
    packaged_units = [json.loads(line) for line in (directory / "units_for_s5.jsonl").read_bytes().splitlines()]
    current_units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == row.import_id)
                                     .order_by(V13Unit.unit_id))).all()
    original = {unit["unit_id"]: unit["content_revision"] for unit in packaged_units}
    current = {unit.unit_id: unit.final_revision or unit.content_revision for unit in current_units}
    packaged_report = json.loads((directory / "s4_report.json").read_bytes())
    if original != current or any(sorted(map(canonical_sha256, packaged_report.get(key, []))) !=
                                  sorted(map(canonical_sha256, report.get(key, [])))
                                  for key in ("quality", "expansions")):
        raise ApiError(409, "DELIVERY_SNAPSHOT_SUPERSEDED", "单元修订或观测已变化，请重新导出后交付")
    signatures, s3 = {}, {}
    if formal:
        signatures = await current_verification_records(db, store, current_units)
        s3 = await formal_s3_evidence(db, store, imported, packaged_report.get("s3_revalidation_import_ids", []))
    current_actions = await handoff_actions(db, store, imported, current_units,
        extended_evidence=packaged_report.get("inventory_version") == FORMAL_INVENTORY_VERSION,
        s3_evidence=s3, verification_records=signatures)
    packaged_actions = [json.loads(line) for line in (directory / "quality_actions.jsonl").read_bytes().splitlines()]
    if sorted(map(canonical_sha256, current_actions)) != sorted(map(canonical_sha256, packaged_actions)):
        raise ApiError(409, "DELIVERY_SNAPSHOT_SUPERSEDED", "质量动作已变化，请重新导出后交付")
    if formal:
        frozen = [json.loads(line) for line in (directory / "verified_annotations.jsonl").read_bytes().splitlines()]
        frozen_pairs = {item["unit_id"]: (item["verification_ref"], item["s3_evidence"]) for item in frozen}
        live_pairs = {unit.unit_id: (signatures[unit.id].record_ref, s3[unit.unit_id]) for unit in current_units}
        if frozen_pairs != live_pairs:
            raise ApiError(409, "DELIVERY_SNAPSHOT_SUPERSEDED", "S3 或 S4 逐题证据已变化，请重新导出")


@router.post("/handoffs/{handoff_id}/sent")
async def sent(handoff_id: str, body: DeliveryInputV2, request: Request, actor: Actor, db: Db) -> dict[str, str]:
    require_role(actor, "lead")
    await lock_scope(db, "v13-delivery:" + handoff_id)
    row = await db.get(V13Handoff, handoff_id)
    if not row:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await _independent(db, actor, row.import_id)
    if row.snapshot_hash != body.snapshot_hash:
        raise ApiError(409, "SNAPSHOT_MISMATCH", "发送证据必须绑定冻结快照")
    store = _store(request)
    manifest = store.read_json(row.manifest_ref)
    formal = manifest["mode"] == "formal"
    sent_status = "HANDOFF_SENT" if formal else "HANDOFF_SENT_DEMO"
    directory = request.app.state.settings.data_dir / "exports-v13" / row.id
    try:
        verify_package(directory, manifest)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ApiError(409, "V13_PACKAGE_INVALID", "发送前必须核对完整冻结过程包") from exc
    signature = canonical_sha256(body.model_dump())
    existing = await db.scalar(select(V13Delivery).where(V13Delivery.handoff_id == row.id,
                                        V13Delivery.idempotency_key == body.idempotency_key))
    if existing:
        if existing.payload_hash != signature:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "相同业务键不能登记不同证据")
        return {"sent_event_id": existing.id, "status": sent_status}
    await assert_current_snapshot(db, store, row, directory, formal=formal)
    if formal:
        destinations = (await db.scalars(select(V13Delivery.evidence_ref)
                        .where(V13Delivery.handoff_id == row.id))).all()
        if any(store.read_json(ref)["destination_ref"] != body.destination_ref for ref in destinations):
            raise ApiError(409, "DELIVERY_DESTINATION_CONFLICT", "正式快照已登记给另一个接收方")
    evidence = V13Delivery(handoff_id=row.id, actor_id=actor.id,
                           idempotency_key=body.idempotency_key, payload_hash=signature,
                           evidence_ref=store.put_json(body.model_dump()))
    db.add(evidence)
    if not row.status.startswith("S5_"):
        row.status = sent_status
    await db.flush()
    audit(db, request, actor.id, "V13_" + sent_status, row.id, {"event_id": evidence.id})
    return {"sent_event_id": evidence.id, "status": row.status}
