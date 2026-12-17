"""S5 attestation callbacks and registration of S5-signed receipt documents."""

import hmac
import json
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import Field, StrictBool, field_validator, model_validator
from sqlalchemy import select

from ..db import lock_scope
from ..domain.contracts import canonical_sha256
from ..models_handoff_v13 import V13Delivery, V13Handoff, V13Receipt
from ..schemas import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.content_store import ContentStore
from ..services.handoffs_v13 import verify_package
from .handoffs_v13 import _independent, _store, assert_current_snapshot

router = APIRouter()
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
EvidenceRef = Annotated[str, Field(pattern=r"^evidence:[A-Za-z0-9_.:-]{1,150}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
Status = Literal["S5_RECEIVED", "S5_PARTIAL_ACK", "S5_ACK", "S5_NACK", "S5_ACCEPTED", "S5_REJECTED"]
FINAL = {"S5_ACCEPTED", "S5_REJECTED"}
TRANSITIONS = {
    "HANDOFF_SENT": {"S5_RECEIVED", "S5_PARTIAL_ACK", "S5_ACK", "S5_NACK"},
    "S5_RECEIVED": {"S5_RECEIVED", "S5_PARTIAL_ACK", "S5_ACK", "S5_NACK"},
    "S5_PARTIAL_ACK": {"S5_PARTIAL_ACK", "S5_ACK", "S5_NACK"},
    "S5_NACK": {"S5_PARTIAL_ACK", "S5_ACK", "S5_NACK"},
    "S5_ACK": {"S5_ACK", "S5_NACK", *FINAL},
}


class ReceiptChecks(StrictModel):
    protocol: StrictBool
    inventory_digests: StrictBool
    counts: StrictBool
    final_revisions: StrictBool
    independent_ab: StrictBool
    kappa_report: StrictBool


class ReceiptIssue(StrictModel):
    code: str = Field(min_length=1, max_length=120)
    location: str = Field(min_length=1, max_length=400)
    expected: str = Field(min_length=1, max_length=1000)
    actual: str = Field(min_length=1, max_length=1000)


class ReceiptV2(StrictModel):
    contract_version: Literal["openkb.s4-s5.v2"]
    receipt_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")
    handoff_id: str = Field(min_length=1, max_length=36)
    snapshot_hash: Digest
    destination_ref: str = Field(pattern=r"^receiver:[A-Za-z0-9_.-]{1,150}$")
    status: Status
    reviewer: str = Field(min_length=1, max_length=160)
    reviewed_at: str = Field(min_length=1, max_length=45)
    evidence_ref: EvidenceRef
    evidence_sha256: Digest
    manifest_sha256: Digest | None = None
    N: Count | None = None
    n: Count | None = None
    m: Count | None = None
    checks: ReceiptChecks | None = None
    missing: list[str] = Field(default_factory=list, max_length=100)
    issues: list[ReceiptIssue] = Field(default_factory=list, max_length=100)
    acceptance_evidence_ref: EvidenceRef | None = None
    acceptance_evidence_sha256: Digest | None = None

    @field_validator("reviewed_at")
    @classmethod
    def require_timezone(cls, value: str) -> str:
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("reviewed_at requires a time zone")
        return value

    @model_validator(mode="after")
    def require_evidence_for_status(self) -> "ReceiptV2":
        if not self.reviewer.strip():
            raise ValueError("reviewer is required")
        if any(not item.strip() or len(item) > 500 for item in self.missing):
            raise ValueError("missing items must be non-empty and at most 500 characters")
        if self.status == "S5_PARTIAL_ACK" and not self.missing:
            raise ValueError("partial ACK must identify missing material")
        if self.status == "S5_NACK" and not self.issues:
            raise ValueError("NACK must identify where evidence differs")
        if self.status == "S5_ACK" or self.status in FINAL:
            if (not self.manifest_sha256 or None in (self.N, self.n, self.m) or not self.checks
                    or not all(self.checks.model_dump().values()) or self.missing or self.issues):
                raise ValueError("ACK/final receipt requires all package checks and counts")
        if self.status in FINAL and (not self.acceptance_evidence_ref or not self.acceptance_evidence_sha256):
            raise ValueError("final decision requires separate S5 acceptance evidence")
        return self


class ReceiptRegistrationV2(StrictModel):
    receipt: ReceiptV2
    signature: Digest


async def authorize_callback(request: Request, x_s4_receipt_token: str | None = Header(default=None)) -> None:
    expected = request.app.state.settings.receipt_token
    if not expected or not hmac.compare_digest(expected.encode(), (x_s4_receipt_token or "").encode()):
        raise ApiError(403, "RECEIPT_SCOPE_REQUIRED", "回执须由配置的 S5 接收方提交")


def receipt_view(row: V13Receipt, store: ContentStore) -> dict[str, Any]:
    content = store.read_json(row.payload_ref)
    return {**content["receipt"], "event_id": row.id, "delivery_id": row.delivery_id,
            "registered_by": row.registered_by, "received_at": row.created_at.isoformat(),
            "payload_hash": row.payload_hash}


async def receipt_history(db: Db, store: ContentStore, handoff_id: str) -> list[dict[str, Any]]:
    rows = (await db.scalars(select(V13Receipt).where(V13Receipt.handoff_id == handoff_id)
                            .order_by(V13Receipt.created_at, V13Receipt.id))).all()
    return [receipt_view(row, store) for row in rows]


async def record_receipt(request: Request, db: Db, handoff_id: str, receipt: ReceiptV2, *,
                         registered_by: str | None = None, signature: str | None = None) -> dict[str, Any]:
    await lock_scope(db, "v13-delivery:" + handoff_id)
    row = await db.get(V13Handoff, handoff_id, populate_existing=True)
    if row is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    if receipt.handoff_id != row.id or receipt.snapshot_hash != row.snapshot_hash:
        raise ApiError(409, "RECEIPT_SNAPSHOT_MISMATCH", "S5 回执的交接编号或快照摘要不符")
    store = _store(request)
    raw = receipt.model_dump(exclude_unset=True)
    payload_hash = canonical_sha256(raw)
    existing = await db.scalar(select(V13Receipt).where(V13Receipt.handoff_id == handoff_id,
                                                        V13Receipt.receipt_id == receipt.receipt_id))
    if existing:
        if existing.payload_hash != payload_hash:
            raise ApiError(409, "RECEIPT_ID_CONFLICT", "同一回执编号已登记其他内容")
        return receipt_view(existing, store)
    manifest = store.read_json(row.manifest_ref)
    if (manifest.get("mode") != "formal" or manifest.get("formal_credential") is not True
            or row.status not in TRANSITIONS and row.status not in FINAL):
        raise ApiError(409, "FORMAL_DELIVERY_REQUIRED", "须先登记正式交接快照的实际发送证据")
    deliveries = (await db.scalars(select(V13Delivery).where(V13Delivery.handoff_id == handoff_id)
                                  .order_by(V13Delivery.created_at, V13Delivery.id))).all()
    delivery = next((item for item in deliveries
                     if store.read_json(item.evidence_ref)["destination_ref"] == receipt.destination_ref), None)
    if delivery is None:
        raise ApiError(409, "RECEIPT_DESTINATION_MISMATCH", "回执接收方与已登记发送去向不符")
    if receipt.status not in TRANSITIONS.get(row.status, set()):
        raise ApiError(409, "RECEIPT_TRANSITION_INVALID", "当前进度不允许此回执，正式结论须先完成过程包 ACK")
    if receipt.manifest_sha256 is not None and receipt.manifest_sha256 != row.manifest_ref["sha256"]:
        raise ApiError(409, "RECEIPT_MANIFEST_MISMATCH", "回执的清单摘要与冻结过程包不符")
    for actual, name in ((receipt.N, "unit_count"), (receipt.n, "sample_count"), (receipt.m, "point_count")):
        if actual is not None and actual != manifest.get(name):
            raise ApiError(409, "RECEIPT_COUNT_MISMATCH", "回执的 N、n 或 m 与冻结过程包不符")
    if receipt.status in FINAL:
        ack = await db.scalar(select(V13Receipt).where(V13Receipt.handoff_id == handoff_id,
                              V13Receipt.status == "S5_ACK").order_by(V13Receipt.created_at.desc()).limit(1))
        if ack is None:
            raise ApiError(409, "RECEIPT_TRANSITION_INVALID", "正式结论须关联已登记的 S5 过程包 ACK")
        ack_content = store.read_json(ack.payload_ref)["receipt"]
        if (receipt.acceptance_evidence_ref == ack_content["evidence_ref"]
                or receipt.acceptance_evidence_sha256 == ack_content["evidence_sha256"]):
            raise ApiError(409, "S5_ACCEPTANCE_EVIDENCE_REQUIRED", "正式验收须提供独立于过程包 ACK 的审核证据")
        if receipt.status == "S5_ACCEPTED":
            directory = request.app.state.settings.data_dir / "exports-v13" / row.id
            try:
                verify_package(directory, manifest)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                raise ApiError(409, "V13_PACKAGE_INVALID", "正式认可须核对完整冻结过程包") from exc
            await assert_current_snapshot(db, store, row, directory, formal=True)
    event = V13Receipt(handoff_id=row.id, delivery_id=delivery.id, registered_by=registered_by,
                       receipt_id=receipt.receipt_id, status=receipt.status, payload_hash=payload_hash,
                       payload_ref=store.put_json({"receipt": raw, "signature": signature}))
    db.add(event)
    row.status = receipt.status
    await db.flush()
    audit(db, request, registered_by, "V13_S5_RECEIPT_RECORDED", row.id,
          {"event_id": event.id, "status": receipt.status, "payload_hash": payload_hash})
    return receipt_view(event, store)


@router.post("/handoffs/{handoff_id}/receipts", dependencies=[Depends(authorize_callback)])
async def callback(handoff_id: str, body: ReceiptV2, request: Request, db: Db) -> dict[str, Any]:
    return await record_receipt(request, db, handoff_id, body)


@router.post("/handoffs/{handoff_id}/receipts/register")
async def register(handoff_id: str, body: ReceiptRegistrationV2, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    secret = request.app.state.settings.receipt_token
    payload = json.dumps(body.receipt.model_dump(exclude_unset=True), ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if not secret or not hmac.compare_digest(hmac.digest(secret.encode(), payload, "sha256").hex(), body.signature):
        raise ApiError(403, "RECEIPT_SIGNATURE_INVALID", "S5 回执签名未通过校验，请核对原始文件")
    handoff = await db.get(V13Handoff, handoff_id)
    if handoff is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await _independent(db, actor, handoff.import_id)
    return await record_receipt(request, db, handoff_id, body.receipt, registered_by=actor.id, signature=body.signature)
