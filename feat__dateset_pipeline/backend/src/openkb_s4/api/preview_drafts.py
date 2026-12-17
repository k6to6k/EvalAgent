"""Isolated synthetic-draft storage used only by the preview launcher."""

import hashlib
import json
import re
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import lock_scope
from ..models import PreviewDraft, now

ROUTE = "/api/s4-preview/draft"
MAX_BODY = 16_384
MAX_DRAFTS = 1000
router = APIRouter()


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["load", "save"]
    key: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    task: Literal["QA-D1-DEMO-0001", "QA-D1-DEMO-0002"]
    text: str = Field(default="", max_length=2000)


async def update_draft(db: AsyncSession, body: DraftRequest) -> dict[str, str | None] | None:
    digest = hashlib.sha256(body.key.encode()).hexdigest()
    if body.operation == "save":
        await lock_scope(db, "preview-draft-capacity")
    timestamp = now()
    cutoff = timestamp - timedelta(days=30)
    if body.operation == "save":
        await db.execute(delete(PreviewDraft).where(PreviewDraft.saved_at < cutoff))
        existing = await db.get(PreviewDraft, (digest, body.task))
        if existing is None:
            count = await db.scalar(select(func.count()).select_from(PreviewDraft))
            if count is not None and count >= MAX_DRAFTS:
                return None
        statement = insert(PreviewDraft).values(
            owner=digest, task=body.task, body=body.text, saved_at=timestamp,
        )
        await db.execute(statement.on_conflict_do_update(
            index_elements=[PreviewDraft.owner, PreviewDraft.task],
            set_={"body": statement.excluded.body, "saved_at": statement.excluded.saved_at},
        ))
        return {"text": body.text, "saved_at": timestamp.isoformat()}
    row = await db.get(PreviewDraft, (digest, body.task))
    if row is None or row.saved_at < cutoff:
        return {"text": "", "saved_at": None}
    return {"text": row.body, "saved_at": row.saved_at.isoformat()}


@router.post(ROUTE, include_in_schema=False)
async def preview_draft(request: Request) -> JSONResponse:
    # Only this cookie-free route supports opaque preview frames. It has no
    # access to users, real tasks or session cookies.
    headers = {"Cache-Control": "no-store", "Vary": "Origin"}
    origin = request.headers.get("origin")
    if origin == "null":
        headers["Access-Control-Allow-Origin"] = "null"
    elif origin and request.headers.get("sec-fetch-site") != "same-origin":
        return JSONResponse({"error": "请求来源不受支持"}, 403, headers=headers)

    def error(message: str, status: int) -> JSONResponse:
        return JSONResponse({"error": message}, status, headers=headers)

    if request.headers.get("content-type", "").partition(";")[0].lower() != "text/plain":
        return error("请求格式不正确", 415)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_BODY:
            return error("草稿过长", 413)
        data.extend(chunk)
    try:
        body = DraftRequest.model_validate(json.loads(data))
    except (ValueError, ValidationError):
        return error("草稿请求无效", 422)
    if body.operation == "save" and not re.search(r"\S", body.text):
        return error("请先填写草稿", 422)
    try:
        async with request.app.state.sessions() as db, db.begin():
            draft = await update_draft(db, body)
    except (OSError, SQLAlchemyError):
        return error("预览草稿暂时无法读写", 503)
    if draft is None:
        return error("预览草稿容量已满", 507)
    return JSONResponse(draft, headers=headers)
