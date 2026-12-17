"""Internal S5 review, authorization, transactional release and read-only archives."""
import asyncio
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from pydantic import Field
from sqlalchemy import func, select

from ..db import lock_scope
from ..domain.contracts import canonical_sha256
from ..domain.v13 import QUOTAS
from ..models import User
from ..models_handoff_v13 import S5Entry, S5Policy, S5Release, V13Delivery, V13Handoff
from ..models_v13 import V13Import, V13Unit
from ..schemas import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.content_store import ContentStore
from ..services.handoffs_v13 import verify_package
from ..services.native_s5 import archive, issue_key, prepare, sign, verify
from ..services.s5 import Handoff, authorize_handoff
from ..services.workflow_v13 import assert_review_visible, get_import, mark_exposure
from .handoffs_v13 import assert_current_snapshot
from .receipts_v13 import ReceiptV2, record_receipt

router = APIRouter()
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class PolicyInput(StrictModel):
    title: str = Field(min_length=1, max_length=160)
    signer_id: str
    hashes: list[Digest] = Field(min_length=1, max_length=100000)


class Approval(StrictModel):
    digest: Digest
    snapshot_hash: Digest


async def current_policy(db: Db) -> S5Policy | None:
    return (await db.scalars(select(S5Policy).order_by(S5Policy.created_at.desc(), S5Policy.id.desc()).limit(1))).first()


@router.get("/overview")
async def overview(request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "admin")
    candidates = {k: n for k, n in await db.execute(select(V13Unit.dataset, func.count()).join(V13Import)
        .where(V13Import.mode == "formal", V13Import.status != "CANCELLED")
        .group_by(V13Unit.dataset))}
    totals = {k: n for k, n in await db.execute(select(S5Entry.dataset, func.count()).group_by(S5Entry.dataset))}
    users = (await db.scalars(select(User).where(User.active.is_(True)))).all()
    policy = await current_policy(db)
    return {"native": request.app.state.settings.s5_config is None,
            "signers": [{"id": u.id, "name": u.display_name, "username": u.username}
                        for u in users if "s5" in u.roles and u.person_id != actor.person_id],
            "policy": {"title": policy.title, "signer_id": policy.signer_id} if policy else None,
            "items": [{"dataset": d, "candidates": candidates.get(d, 0), "released": totals.get(d, 0)}
                      for d in sorted(set(QUOTAS) | set(candidates) | set(totals))]}


@router.post("/policy")
async def configure(body: PolicyInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "admin")
    await lock_scope(db, "s5-native-release")
    user = await db.get(User, body.signer_id)
    if not user or not user.active or "s5" not in user.roles or user.person_id == actor.person_id:
        raise ApiError(422, "S5_BAD_SIGNER", "请选择独立的在职 S5 专员。")
    root = request.app.state.settings.data_dir
    ref = ContentStore(root / "controlled").put_json(sorted(set(body.hashes)))
    identity = str(uuid4())
    policy = S5Policy(id=identity, admin_id=actor.id, signer_id=user.id, title=body.title,
                      corpus_ref=ref, public_key=issue_key(root, identity))
    db.add(policy)
    await db.flush()
    audit(db, request, actor.id, "S5_POLICY_CREATED", policy.id, {"signer": user.id, "index": ref["sha256"]})
    return {"id": policy.id}


async def inspect_batch(identity: str, request: Request, actor: Actor, db: Db) -> tuple[Handoff, S5Policy | None, dict[str, Any]]:
    require_role(actor, "s5")
    settings = request.app.state.settings
    if settings.s5_config is not None:
        raise ApiError(409, "S5_EXTERNAL", "当前部署使用外部管线。")
    row = await db.get(V13Handoff, identity, populate_existing=True)
    if not row or row.status != "EXPORTED_FORMAL":
        raise ApiError(409, "S5_NOT_PENDING", "请刷新批次，只有未外发的正式快照可内置入库。")
    await authorize_handoff(db, actor, row)
    issuer = await db.get(User, row.creator_id)
    store = ContentStore(settings.data_dir / "controlled")
    manifest = store.read_json(row.manifest_ref)
    if manifest.get("formal_credential") is not True or not manifest.get("business_batch_id"):
        raise ApiError(409, "S5_FORMAL_REQUIRED", "请重新生成正式快照。")
    directory = settings.data_dir / "exports-v13" / row.id
    try:
        await asyncio.to_thread(verify_package, directory, manifest)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise ApiError(409, "S5_PACKAGE_INVALID", "冻结文件或审核证据校验失败。") from exc
    await assert_current_snapshot(db, store, row, directory, formal=True)
    handoff = Handoff(row, store, directory, manifest)
    policy = await current_policy(db)
    imported = await get_import(db, row.import_id)
    package = await prepare(db, handoff, policy, store.read_json(imported.source_ref))
    if issuer and issuer.person_id == actor.person_id and policy and policy.signer_id == actor.id:
        raise ApiError(403, "S5_ISSUER", "S4 签发人不得签核本人签发的快照。")
    return handoff, policy, package


async def expose(db: Db, actor: Actor, row: V13Handoff) -> None:
    for unit in await db.scalars(select(V13Unit).where(V13Unit.import_id == row.import_id)):
        await assert_review_visible(db, actor, unit)
        mark_exposure(db, actor, unit, None, "HANDOFF_DOWNLOAD")


@router.post("/{identity}/review")
async def review(identity: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    handoff, policy, package = await inspect_batch(identity, request, actor, db)
    await expose(db, actor, handoff.row)
    digest = canonical_sha256(package)
    audit(db, request, actor.id, "S5_NATIVE_REVIEW", identity, {"digest": digest})
    return {"package": package, "digest": digest, "authorized": bool(policy and policy.signer_id == actor.id),
            "index": policy.title if policy else None}


@router.post("/{identity}/publish")
async def publish(identity: str, body: Approval, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    from .s5 import receipt_payload

    require_role(actor, "s5")
    await lock_scope(db, "s5-native-release")
    await lock_scope(db, "v13-delivery:" + identity)
    handoff, policy, package = await inspect_batch(identity, request, actor, db)
    row = handoff.row
    if not policy or policy.signer_id != actor.id:
        raise ApiError(403, "S5_SIGNER_REQUIRED", "请由管理员授权的 S5 签核人提交。")
    digest = canonical_sha256(package)
    if row.snapshot_hash != body.snapshot_hash or digest != body.digest:
        raise ApiError(409, "S5_STALE", "材料或授权已变化，请重新检查。")
    if package["validation_report.json"]["problems"]:
        raise ApiError(409, "S5_BLOCKED", "检查未通过，请先处理问题。")
    signature = sign(request.app.state.settings.data_dir, policy, digest)
    release = S5Release(handoff_id=identity, batch_id=handoff.manifest["business_batch_id"], signer_id=actor.id,
                        policy_id=policy.id, digest=digest, signature=signature, package=package)
    db.add(release)
    await db.flush()
    for m, p in zip(package["metadata.jsonl"], package["provenance.jsonl"], strict=True):
        db.add(S5Entry(release_id=release.id, dataset=m["dataset"], number=p["unit_id"],
                       question_hash=p["question_hash"], gold_hash=p["gold_hash"]))
    receiver = "receiver:s5-internal"
    evidence = {"destination_ref": receiver, "snapshot_hash": row.snapshot_hash, "release_id": release.id}
    db.add(V13Delivery(handoff_id=row.id, actor_id=actor.id, idempotency_key=release.id,
                       payload_hash=canonical_sha256(evidence), evidence_ref=handoff.store.put_json(evidence)))
    row.status = "HANDOFF_SENT"
    await db.flush()
    for status in ("S5_ACK", "S5_ACCEPTED"):
        proof = handoff.store.put_json({**evidence, "status": status, "digest": digest, "signature": signature})
        receipt = receipt_payload(handoff, receiver, actor, status + "-" + release.id, status, proof)
        if status == "S5_ACCEPTED":
            receipt.update(acceptance_evidence_ref=receipt["evidence_ref"], acceptance_evidence_sha256=proof["sha256"])
        await record_receipt(request, db, identity, ReceiptV2.model_validate(receipt), registered_by=actor.id)
    audit(db, request, actor.id, "S5_NATIVE_RELEASED", identity, {"digest": digest, "release": release.id})
    return {"id": release.id, "status": row.status}


@router.get("/{identity}/archive.zip")
async def download(identity: str, request: Request, actor: Actor, db: Db) -> Response:
    require_role(actor, "s5")
    row = await db.get(V13Handoff, identity)
    release = await db.scalar(select(S5Release).where(S5Release.handoff_id == identity))
    if not row or not release or row.status != "S5_ACCEPTED":
        raise ApiError(404, "S5_NOT_RELEASED", "尚未入库。")
    await authorize_handoff(db, actor, row)
    digest = canonical_sha256(release.package)
    policy = await db.get(S5Policy, release.policy_id)
    if not policy or digest != release.digest or release.package["manifest.json"]["handoff_id"] != row.id:
        raise ApiError(409, "S5_SIGNATURE", "冻结文件签名不匹配。")
    verify(policy.public_key, digest, release.signature)
    await expose(db, actor, row)
    audit(db, request, actor.id, "S5_NATIVE_DOWNLOADED", identity, {"digest": digest})
    return Response(archive(release.package), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="s5-{identity}.zip"', "Cache-Control": "no-store"})
