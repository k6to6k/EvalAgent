"""Role-scoped S5 page operations backed by durable release jobs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field
from sqlalchemy import select

from ..db import lock_scope
from ..models import Job
from ..models_handoff_v13 import V13Handoff, V13Receipt
from ..models_v13 import V13Unit
from ..schemas import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.content_store import ContentStore
from ..services.jobs import enqueue
from ..services.s5 import (
    DELIVERABLES,
    JOB,
    OPERATIONS,
    SENT,
    Handoff,
    Runtime,
    authorize_handoff,
    file_inventory,
    get_job,
    ledger_still_released,
    load_handoff,
    sha256_bytes,
)
from ..services.workflow_v13 import assert_review_visible, hidden_import_ids, mark_exposure
from .native_s5 import router as native_router
from .receipts_v13 import ReceiptV2, record_receipt

router = APIRouter()
router.include_router(native_router, prefix="/native")
CHECKS = ("protocol", "inventory_digests", "counts", "final_revisions", "independent_ab", "kappa_report")


class RunInput(StrictModel):
    operation: Literal["prepare", "check", "sign", "submit"]
    request_id: str = Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    snapshot_hash: str = Field(pattern="^[a-f0-9]{64}$")
    previous_job_id: str | None = Field(default=None, max_length=36)


def job_view(job: Job) -> dict[str, Any]:
    result = job.result or {}
    return {
        "id": job.id, "operation": job.payload["operation"], "state": job.state,
        "previous_job_id": job.payload.get("previous_job_id"),
        "error_code": job.error_code, "error_message": job.error_message,
        "result": {key: result[key] for key in (
            "version", "input_snapshot_sha256", "package_sha256", "release_authorized",
            "receipt_id", "receipt_state", "checks", "reasons", "ledger",
        ) if key in result},
    }


@router.get("/handoffs")
async def inbox(request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "s5")
    settings = request.app.state.settings
    store = ContentStore(settings.data_dir / "controlled")
    hidden = await hidden_import_ids(db, actor)
    native = settings.s5_config is None
    states = {"EXPORTED_FORMAL", "S5_ACCEPTED"} if native else SENT
    rows = (await db.scalars(select(V13Handoff).where(V13Handoff.status.in_(states),
        V13Handoff.import_id.not_in(hidden)).order_by(V13Handoff.created_at.desc()))).all()
    items = []
    for row in rows:
        if native and row.status == "S5_ACCEPTED":
            from ..models_handoff_v13 import S5Release
            if not await db.scalar(select(S5Release.id).where(S5Release.handoff_id == row.id)):
                continue
        try:
            await authorize_handoff(db, actor, row)
        except ApiError as exc:
            if exc.status not in {403, 404}:
                raise
            continue
        manifest = store.read_json(row.manifest_ref)
        if (manifest.get("mode") == "formal" and manifest.get("formal_credential") is True
                and manifest.get("business_batch_id")):
            items.append({
                "id": row.id, "batch_id": manifest["business_batch_id"], "status": row.status,
                "snapshot_hash": row.snapshot_hash, "unit_count": manifest["unit_count"],
                "manifest_sha256": row.manifest_ref["sha256"],
            })
    return {"configured": not native, "native": native, "items": items}


@router.get("/handoffs/{handoff_id}/jobs")
async def jobs(handoff_id: str, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "s5")
    row = await db.get(V13Handoff, handoff_id)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "交接批次不存在。")
    await authorize_handoff(db, actor, row)
    matched = (await db.scalars(select(Job).where(Job.kind == JOB,
        Job.payload["handoff_id"].as_string() == handoff_id).order_by(Job.created_at.desc()).limit(80))).all()
    return {"items": [job_view(job) for job in matched]}


@router.post("/handoffs/{handoff_id}/jobs", status_code=202)
async def start(handoff_id: str, body: RunInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "s5")
    settings = request.app.state.settings
    runtime = Runtime.load(settings)
    handoff = await load_handoff(db, settings, actor, handoff_id, runtime)
    if handoff.row.snapshot_hash != body.snapshot_hash:
        raise ApiError(409, "S5_HANDOFF_STALE", "交接快照已变化，请刷新。")
    payload = {"handoff_id": handoff_id, **body.model_dump(mode="json")}
    key = f"s5:{handoff_id}:{actor.id}:{body.request_id}"
    existing = await db.scalar(select(Job).where(Job.business_key == key))
    if existing:
        if existing.payload != payload:
            raise ApiError(409, "S5_JOB_KEY_CONFLICT", "同一请求编号已用于其他操作。")
        if existing.state != "FAILED":
            return job_view(existing)
    active = await db.scalar(select(Job.id).where(
        Job.kind == JOB, Job.payload["handoff_id"].as_string() == handoff_id,
        Job.state.in_(("PENDING", "RUNNING")),
    ).limit(1))
    if active:
        raise ApiError(409, "S5_JOB_ACTIVE", "该交接批已有操作在运行，请等待结果。")
    if required := OPERATIONS[body.operation]:
        previous = await get_job(db, handoff_id, body.previous_job_id or "")
        if previous.state != "DONE" or previous.payload["operation"] != required:
            raise ApiError(409, "S5_JOB_PREREQUISITE", "请先完成同一批次的上一项操作。")
    if body.operation in {"sign", "submit"} and handoff.row.status != "S5_ACK":
        raise ApiError(409, "S5_ACK_REQUIRED", "请先登记过程包 ACK。")
    if body.operation == "sign" and actor.person_id not in runtime.signers:
        raise ApiError(403, "S5_SIGNER_REQUIRED", "此账号未登记正式 S5 签核权限。")
    job = await enqueue(db, JOB, key, actor.id, payload)
    audit(db, request, actor.id, "S5_JOB_REQUESTED", handoff_id, {"job_id": job.id, "operation": body.operation})
    return job_view(job)


@router.get("/handoffs/{handoff_id}/jobs/{job_id}/artifacts/{filename}")
async def artifact(handoff_id: str, job_id: str, filename: str, request: Request, actor: Actor, db: Db) -> Any:
    require_role(actor, "s5")
    settings = request.app.state.settings
    runtime = Runtime.load(settings)
    handoff = await load_handoff(db, settings, actor, handoff_id, runtime)
    job = await get_job(db, handoff_id, job_id)
    if job.state != "DONE" or job.payload["operation"] not in {"prepare", "submit"} or job.result is None:
        raise ApiError(404, "NOT_FOUND", "S5 交付文件尚未生成。")
    result = job.result
    if filename == "snapshot.json" and job.payload["operation"] == "prepare":
        snapshot = {key: val for key, val in result.items() if key not in {"plan", "files"}}
        return JSONResponse(snapshot, headers={
            "Cache-Control": "no-store", "Content-Disposition": 'attachment; filename="snapshot.json"'})
    if filename not in DELIVERABLES:
        raise ApiError(404, "NOT_FOUND", "交付文件不存在。")
    if job.payload["operation"] == "prepare":
        root = runtime.pipeline_root
        folder = (root / result["plan"]).parent / "six-files"
    else:
        root = runtime.state_dir
        folder = Path(result["published"])
    path = (folder / filename).resolve()
    if (not path.is_relative_to(root) or not path.is_file()
            or sha256_bytes(path) != result.get("files", {}).get(filename)):
        raise ApiError(409, "S5_ARTIFACT_CHANGED", "交付文件缺失或与生成时的摘要不符。")
    units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == handoff.row.import_id))).all()
    for unit in units:
        await assert_review_visible(db, actor, unit)
        mark_exposure(db, actor, unit, None, "HANDOFF_DOWNLOAD")
    audit(db, request, actor.id, "S5_ARTIFACT_DOWNLOADED", handoff_id, {"job_id": job.id, "filename": filename})
    return FileResponse(path, filename=filename, headers={"Cache-Control": "no-store"})


def receipt_payload(handoff: Handoff, receiver: str, actor: Actor,
                    receipt_id: str, status: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "contract_version": "openkb.s4-s5.v2", "receipt_id": receipt_id,
        "handoff_id": handoff.row.id, "snapshot_hash": handoff.row.snapshot_hash,
        "destination_ref": receiver, "status": status, "reviewer": actor.person_id,
        "reviewed_at": datetime.now(UTC).isoformat(), "evidence_ref": f"evidence:{evidence['sha256']}",
        "evidence_sha256": evidence["sha256"], "manifest_sha256": handoff.row.manifest_ref["sha256"],
        "N": handoff.manifest["unit_count"], "n": handoff.manifest["sample_count"],
        "m": handoff.manifest["point_count"], "checks": dict.fromkeys(CHECKS, True),
    }


@router.post("/handoffs/{handoff_id}/ack")
async def ack(handoff_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "s5")
    settings = request.app.state.settings
    runtime = Runtime.load(settings)
    await lock_scope(db, "v13-delivery:" + handoff_id)
    handoff = await load_handoff(db, settings, actor, handoff_id, runtime)
    if handoff.row.status in {"S5_ACK", "S5_ACCEPTED"}:
        return {"status": handoff.row.status}
    proof = handoff.store.put_json({
        "kind": "S5_PROCESS_ACK", "handoff_id": handoff_id,
        "snapshot_hash": handoff.row.snapshot_hash, "manifest_sha256": handoff.row.manifest_ref["sha256"],
        "checks": list(CHECKS),
    })
    # New acknowledgement after a NACK is a separate event.
    last = await db.scalar(select(V13Receipt.id).where(V13Receipt.handoff_id == handoff_id)
                           .order_by(V13Receipt.created_at.desc(), V13Receipt.id.desc()).limit(1))
    receipt_id = "s5-ack-" + handoff_id + ("-" + last if last else "")
    body = receipt_payload(handoff, runtime.receiver, actor, receipt_id, "S5_ACK", proof)
    return await record_receipt(request, db, handoff_id, ReceiptV2.model_validate(body), registered_by=actor.id)


@router.post("/handoffs/{handoff_id}/jobs/{job_id}/publish-receipt")
async def publish_receipt(handoff_id: str, job_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "s5")
    settings = request.app.state.settings
    runtime = Runtime.load(settings)
    await lock_scope(db, "v13-delivery:" + handoff_id)
    handoff = await load_handoff(db, settings, actor, handoff_id, runtime)
    job = await get_job(db, handoff_id, job_id)
    result = job.result or {}
    ledger = result.get("ledger", {})
    if (job.state, job.payload["operation"], ledger.get("mode"), ledger.get("state")) != (
        "DONE", "submit", "official", "released"
    ) or not result.get("ledger_batch_sha256"):
        raise ApiError(409, "S5_LEDGER_NOT_RELEASED", "该任务尚未取得正式入库回执。")
    if (not ledger_still_released(runtime, result["ledger_batch_sha256"], handoff.manifest["business_batch_id"])
            or file_inventory(runtime.state_dir, Path(result["published"])) != result.get("files")):
        raise ApiError(409, "S5_RELEASE_CHANGED", "正式台账或冻结文件与提交记录不一致。")
    receipt_id = "s5-release-" + str(result["receipt_id"])
    if handoff.row.status == "S5_ACCEPTED":
        existing = await db.scalar(select(V13Receipt).where(V13Receipt.handoff_id == handoff_id,
                                                             V13Receipt.receipt_id == receipt_id))
        if existing is None:
            raise ApiError(409, "S5_RECEIPT_ALREADY_ACCEPTED", "这份快照已关联其他正式回执。")
        return {"status": "S5_ACCEPTED", "receipt_id": receipt_id}
    proof = handoff.store.put_json({
        "kind": "S5_LEDGER_RELEASE", "handoff_id": handoff_id, "snapshot_hash": handoff.row.snapshot_hash,
        "receipt_id": result["receipt_id"], "ledger_batch_sha256": result["ledger_batch_sha256"],
        "ledger": ledger, "files": result["files"],
    })
    body = receipt_payload(handoff, runtime.receiver, actor, receipt_id, "S5_ACCEPTED", proof)
    body.update(acceptance_evidence_ref=body["evidence_ref"], acceptance_evidence_sha256=body["evidence_sha256"])
    return await record_receipt(request, db, handoff_id, ReceiptV2.model_validate(body), registered_by=actor.id)
