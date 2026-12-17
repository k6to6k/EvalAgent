"""驾驶舱、批次、隔离仓及对账路由；业务全部在 platform/pipeline 服务层。"""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.envelope import ok
from app.errors import ERR_VALIDATION, err
from app.schemas import (
    BATCH_ID_PATTERN,
    DatasetCreate,
    DatasetMetadataUpdate,
    ProductionBatchCreate,
    QuarantineAction,
    QuarantineCreate,
    ReconciliationRequest,
)
from app.services import pipeline, platform

router = APIRouter(tags=["platform"])


@router.get("/dashboard")
async def dashboard(request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.dashboard(session), request.state.request_id)


@router.post("/batches/{batch_id}/delivery-package", status_code=201)
async def upload_delivery_package(
    batch_id: str,
    request: Request,
    dataset_code: str = Form(...),
    questions: UploadFile = File(...),
    gold: UploadFile = File(...),
    metadata: UploadFile = File(...),
    provenance: UploadFile = File(...),
    validation_report: UploadFile = File(...),
    manifest: UploadFile = File(...),
    plan: UploadFile | None = File(default=None),
    policy: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_session),
):
    """上传 S5 六文件交付包（可选附带 plan/policy），写入受控目录并在配置齐全时自动登记批次。"""
    if not re.fullmatch(BATCH_ID_PATTERN, batch_id):
        raise err(ERR_VALIDATION, "批次编号格式应为 B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN")
    uploads = (
        ("questions.jsonl", questions), ("gold.jsonl", gold), ("metadata.jsonl", metadata),
        ("provenance.jsonl", provenance), ("validation_report.json", validation_report),
        ("manifest.json", manifest), ("plan.json", plan), ("policy.json", policy),
    )
    files = {name: await item.read() for name, item in uploads if item is not None}
    result = await platform.upload_delivery_package(session, batch_id, dataset_code, files, request.state.role)
    return ok(result, request.state.request_id)


@router.get("/batches")
async def batches(request: Request, dataset_id: str | None = None, session: AsyncSession = Depends(get_session)):
    return ok({"items": await platform.list_batches(session, dataset_id)}, request.state.request_id)


@router.post("/batches", status_code=201)
async def create_batch(payload: ProductionBatchCreate, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.create_batch(session, payload, request.state.role), request.state.request_id)


@router.get("/batches/{batch_id}")
async def get_batch(batch_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    items = await platform.list_batches(session, None)
    row = next((item for item in items if item["batch_id"] == batch_id), None)
    if row is None:
        from app.errors import ERR_NOT_FOUND, err
        raise err(ERR_NOT_FOUND, "批次不存在")
    return ok(row, request.state.request_id)


@router.post("/batches/{batch_id}/validate")
async def validate_batch(batch_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.validate_batch(session, batch_id), request.state.request_id)


@router.post("/batches/{batch_id}/deliver")
async def deliver_batch(batch_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.deliver_batch(session, batch_id), request.state.request_id)


@router.post("/batches/{batch_id}/reconcile")
async def reconcile_batch(batch_id: str, payload: ReconciliationRequest, request: Request, session: AsyncSession = Depends(get_session)):
    if payload.batch_id != batch_id:
        from app.errors import ERR_VALIDATION, err
        raise err(ERR_VALIDATION, "路径与请求批次不一致")
    return ok(await platform.reconcile_batch(session, batch_id, payload.reference, payload.quotas, payload.plan), request.state.request_id)


@router.get("/quarantine")
async def quarantine(request: Request, session: AsyncSession = Depends(get_session)):
    return ok({"items": await platform.list_quarantine(session)}, request.state.request_id)


@router.post("/quarantine", status_code=201)
async def create_quarantine(payload: QuarantineCreate, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.create_quarantine(session, payload, request.state.role), request.state.request_id)


@router.post("/quarantine/{quarantine_id}/actions")
async def handle_quarantine(quarantine_id: str, payload: QuarantineAction, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.handle_quarantine(session, quarantine_id, payload, request.state.role), request.state.request_id)


@router.get("/ledger")
async def ledger(request: Request):
    return ok(await asyncio.to_thread(pipeline.readonly_ledger_facts), request.state.request_id)


@router.post("/datasets", status_code=201)
async def create_dataset(payload: DatasetCreate, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.create_dataset(session, payload, request.state.role), request.state.request_id)


@router.patch("/datasets/{dataset_id}")
async def update_dataset(dataset_id: str, payload: DatasetMetadataUpdate, request: Request, session: AsyncSession = Depends(get_session)):
    return ok(await platform.update_dataset(session, dataset_id, payload.name, request.state.role), request.state.request_id)
