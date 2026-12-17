"""Explicit v2 HTTP surface for v1.3 full verification and observation."""

import asyncio
import json
from typing import Any, Literal

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import Select, case, func, or_, select, update

from ..db import lock_scope
from ..domain import v13 as domain
from ..domain.contracts import canonical_sha256
from ..models import User, now
from ..models_v13 import (
    V13Assignment,
    V13Batch,
    V13Draft,
    V13Import,
    V13Issue,
    V13LateSubmission,
    V13QualityAction,
    V13Revision,
    V13Submission,
    V13Unit,
)
from ..schemas_v13 import (
    DraftInput,
    IssueCreate,
    IssueResolve,
    NewRoundInput,
    ObservationBatchCreate,
    QualityActionCreate,
    ReplacementInput,
    RevisionCreate,
    RevisionVerify,
    SubmitInput,
    TaskPauseInput,
    VerificationBatchCreate,
)
from ..security import Actor, ApiError, Db, require_role
from ..services.assignment_report_v13 import assignment_report
from ..services.carryover_v13 import (
    copy_primary,
    original_assignments,
    promote_primary,
    read_carryover,
    restore_incomplete,
)
from ..services.common import audit
from ..services.gold_decisions import pair_result
from ..services.learning_v13 import check_import_isolated
from ..services.relabel_v13 import relabel_required, require_calibrated_round
from ..services.workflow_v13 import (
    accepted_observation,
    annotator,
    approved_profile,
    assert_assignment_compatible,
    assert_frozen_profile,
    assert_review_visible,
    assert_task_writable,
    assert_unexposed,
    assignment_eligibility,
    batch_specialized_approval,
    batch_view,
    batch_vocabulary,
    bind_profile,
    business_access,
    current_submissions,
    family_keys,
    frozen_hash,
    frozen_profile_snapshot,
    get_batch,
    get_import,
    handoff_locked,
    hidden_import_ids,
    import_report,
    main_release,
    mark_exposure,
    own_task,
    plan_cancelled,
    profile_binding,
    read_draft,
    require_primary_review,
    review_blocked_family_keys,
    review_edit_block,
    split_unit,
    store_for,
    task_paused,
    task_view,
    verification_record,
)
from .quality_pilot import router as pilot_router

router = APIRouter()
router.include_router(pilot_router)
# This value is server-controlled and persisted once. Old imports retain their original rules.
NEW_IMPORT_FULL_DUAL = True


def source_view(item: V13Import, count: int) -> dict[str, Any]:
    return {"id": item.id, "full_dual": item.full_dual, "batch_id": item.batch_id, "source_revision": item.source_revision,
            "mode": item.mode, "status": item.status, "unit_count": count, "N": count,
            "tasks_paused_at": item.tasks_paused_at.isoformat() if item.tasks_paused_at else None,
            "blocked_reasons": [reason for reason in item.blockers
                                if item.mode != "formal" or reason not in domain.PRE_CHECKLIST_FORMAL_BLOCKERS],
            "created_at": item.created_at.isoformat(),
            "contract_version": "openkb.s3-s4.v2"}


@router.get("/profiles")
async def profiles(actor: Actor) -> list[dict[str, Any]]:
    from ..domain.profiles_v13 import SPECIALIZED_HANDOFF_DATASETS

    quotas = domain.QUOTAS
    return [{"dataset": key, "quota": quota, "version": "s4-v1.3",
             "review_version": "openkb.s4-review.v3", "manual_version": "manual-v1.3",
             "kind": "extraction" if key == "QA-D6" else "security" if key.startswith("SEC") else "qa",
             "formal_enabled": key not in SPECIALIZED_HANDOFF_DATASETS,
             "blocked_reasons": ["SPECIALIZED_APPROVAL_REQUIRED:" + key] if key in SPECIALIZED_HANDOFF_DATASETS else []}
            for key, quota in quotas.items()]


@router.post("/imports", status_code=201)
async def create_import(body: dict[str, Any], request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > request.app.state.settings.max_import_bytes:
        raise ApiError(413, "IMPORT_TOO_LARGE", "导入材料超过允许大小")
    normalized = await asyncio.to_thread(domain.validate_envelope, body)
    content_hash = canonical_sha256(normalized)
    await lock_scope(db, "v13-import:" + normalized["batch_id"] + ":" + normalized["source_revision"])
    existing = await db.scalar(select(V13Import).where(V13Import.batch_id == normalized["batch_id"],
                                                       V13Import.source_revision == normalized["source_revision"]).with_for_update())
    store = store_for(request)
    if existing:
        if existing.status == "CANCELLED":
            raise ApiError(409, "IMPORT_CANCELLED", "该接入记录已删除。如需重新送审，请使用新的来源版本。")
        if existing.content_hash != content_hash:
            raise ApiError(409, "SOURCE_REVISION_CONFLICT", "相同来源版本内容不同，须显式增加来源版本")
        units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == existing.id))).all()
        for unit in units:
            mark_exposure(db, actor, unit, None, "IMPORT_UPLOADED")
        return source_view(existing, len(units))
    await check_import_isolated(db, store, normalized["units"])
    imported = V13Import(full_dual=NEW_IMPORT_FULL_DUAL, batch_id=normalized["batch_id"], source_revision=normalized["source_revision"],
                         mode=normalized["mode"], content_hash=content_hash,
                         source_ref=await asyncio.to_thread(store.put_json, normalized), creator_id=actor.id,
                         blockers=domain.source_blockers(normalized), status="WAITING_VERIFICATION")
    db.add(imported)
    await db.flush()
    for unit in normalized["units"]:
        material, gold = split_unit(unit)
        material_ref = await asyncio.to_thread(store.put_json, material)
        gold_ref = await asyncio.to_thread(store.put_json, gold)
        unit_ref = await asyncio.to_thread(store.put_json, unit)
        index = V13Unit(import_id=imported.id, unit_id=unit["unit_id"], dataset=unit["dataset"],
                        difficulty=unit["difficulty"], content_revision=canonical_sha256(unit),
                        material_ref=material_ref, gold_ref=gold_ref,
                        source_ref=unit_ref, family_keys=family_keys(unit))
        db.add(index)
        mark_exposure(db, actor, index, None, "IMPORT_UPLOADED")
    audit(db, request, actor.id, "V13_IMPORT_CREATED", imported.id, {"source_hash": content_hash, "N": len(normalized["units"])})
    return source_view(imported, len(normalized["units"]))


@router.get("/imports")
async def imports(actor: Actor, db: Db, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    hidden = await hidden_import_ids(db, actor)
    query = select(V13Import).where(V13Import.status != "CANCELLED", V13Import.id.notin_(hidden))
    rows = (await db.scalars(query.order_by(V13Import.created_at.desc()).offset(offset).limit(limit))).all()
    items = []
    for row in rows:
        count = await db.scalar(select(func.count()).select_from(V13Unit).where(V13Unit.import_id == row.id))
        items.append(source_view(row, count or 0))
    return {"items": items, "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.get("/imports/{import_id}/report")
async def report(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    await business_access(db, actor, import_id)
    imported = await get_import(db, import_id)
    if NEW_IMPORT_FULL_DUAL and not imported.full_dual:
        total = await db.scalar(select(func.count()).select_from(V13Unit).where(V13Unit.import_id == imported.id))
        return {"N": total, "n": 0, "m": 0, "full_dual": False, "observation_completed": 0,
                "verification_completed": 0, "content_ready": False, "content_blockers": ["LEGACY_UPGRADE_REQUIRED"],
                "readiness": "LEGACY_UPGRADE_REQUIRED"}
    result = await import_report(db, store_for(request), imported, with_queue=True)
    if result["quality"] or result.get("pair_queue"):
        for unit in (await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id))).all():
            await lock_operator_exposure(db, actor, imported.id)
            mark_exposure(db, actor, unit, None, "QUALITY_REPORT_READ")
    return result


async def lock_operator_exposure(db: Db, actor: User, import_id: str) -> None:
    # Serialize exposure with planning, then re-check any just-committed assignment.
    await lock_scope(db, "v13-person:" + actor.person_id)
    await business_access(db, actor, import_id)


@router.get("/imports/{import_id}")
async def import_detail(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    await business_access(db, actor, import_id)
    imported = await get_import(db, import_id)
    units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id))).all()
    for unit in units:
        mark_exposure(db, actor, unit, None, "SOURCE_READ")
    retained = read_carryover(imported, store_for(request)).get("retained", {})
    originals = await original_assignments(db, store_for(request), imported, units) if imported.carryover_ref else {}
    return {**source_view(imported, len(units)), "original_primary_count": len(originals),
             "original_complete_count": sum(bool(row.get("review_id")) for row in originals.values()),
             "retained_primary": [
                {"unit_id": uid, "dataset": row["dataset"], "user_id": row["user_id"]}
                for uid, row in sorted(retained.items())
             ], "units": [{"unit_index_id": unit.id, "unit_id": unit.unit_id,
             "dataset": unit.dataset, "difficulty": unit.difficulty, "content_revision": unit.content_revision,
             "final_revision": unit.final_revision} for unit in units]}


@router.post("/imports/{import_id}/upgrade-full-dual")
async def upgrade_full_dual(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    imported = await get_import(db, import_id, lock=True)
    await business_access(db, actor, import_id)
    store = store_for(request)
    units = list(await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id)))
    if imported.full_dual:
        return {"retained": len(read_carryover(imported, store).get("retained", {})), "total": len(units)}
    if await handoff_locked(db, imported.id):
        raise ApiError(409, "LEGACY_SOURCE_CLOSED", "已交接的原批须通过关联新版继续")
    result = await promote_primary(db, store, imported, units)
    audit(db, request, actor.id, "V13_LEGACY_PROMOTED", imported.id, result)
    return result


async def assert_cancellable(db: Db, imported: V13Import) -> None:
    if imported.status == "RETURNED_TO_S2":
        raise ApiError(409, "RETURNED_TO_S2", "原批已退回 S2，须保留退回记录。")
    if await handoff_locked(db, imported.id):
        raise ApiError(409, "HANDOFF_LOCKED", "本批已进入交接，须保留接入记录和计划。")


async def cancel_batches(db: Db, batches: list[V13Batch]) -> None:
    if not batches:
        return
    for batch in batches:
        batch.state = "CANCELLED"
    await db.execute(update(V13Assignment).where(
        V13Assignment.batch_id.in_([batch.id for batch in batches]),
        V13Assignment.active.is_(True),
    ).values(active=False))


@router.delete("/imports/{import_id}", status_code=204, response_class=Response)
async def delete_import(import_id: str, request: Request, actor: Actor, db: Db) -> Response:
    require_role(actor, "lead")
    imported = await get_import(db, import_id, lock=True, include_cancelled=True)
    await business_access(db, actor, import_id)
    if imported.status != "CANCELLED":
        await assert_cancellable(db, imported)
        batches = list((await db.scalars(select(V13Batch).where(
            V13Batch.import_id == import_id, V13Batch.state != "CANCELLED",
        ))).all())
        await cancel_batches(db, batches)
        imported.status = "CANCELLED"
        audit(db, request, actor.id, "V13_IMPORT_CANCELLED", import_id,
              {"cancelled_batch_ids": [batch.id for batch in batches]})
    return Response(status_code=204)


def set_task_pause(db: Db, request: Request, actor: Actor, item: V13Import | V13Batch,
                   scope: str, paused: bool) -> dict[str, str | None]:
    if paused != (item.tasks_paused_at is not None):
        item.tasks_paused_at = now() if paused else None
        event = "PAUSED" if paused else "RESUMED"
        audit(db, request, actor.id, f"V13_{scope}_TASKS_{event}", item.id)
    return {"tasks_paused_at": item.tasks_paused_at.isoformat() if item.tasks_paused_at else None}


@router.put("/imports/{import_id}/task-pause")
async def set_import_task_pause(import_id: str, body: TaskPauseInput, request: Request,
                                actor: Actor, db: Db) -> dict[str, str | None]:
    require_role(actor, "lead")
    imported = await get_import(db, import_id, lock=True)
    await business_access(db, actor, import_id)
    return set_task_pause(db, request, actor, imported, "IMPORT", body.paused)


def verification_recipients(units: list[V13Unit], body: VerificationBatchCreate) -> dict[str, str]:
    unit_ids = {unit.unit_id for unit in units}
    if body.unit_assignees.keys() - unit_ids:
        raise ApiError(422, "ASSIGNMENT_UNIT_OUT_OF_SCOPE", "逐题指定的题号必须属于当前接入批次和数据集")
    remaining = sorted(unit_ids - body.unit_assignees.keys())
    auto_assignees = list(dict.fromkeys(body.assignee_ids))
    if remaining and not auto_assignees:
        raise ApiError(422, "UNASSIGNED_VERIFICATION_UNITS", "请为全部题目指定核实员，或为剩余题目勾选自动分配人员")
    return {
        **body.unit_assignees,
        **{unit_id: auto_assignees[index % len(auto_assignees)] for index, unit_id in enumerate(remaining)},
    }


async def prepare_batch(db: Db, body: VerificationBatchCreate | ObservationBatchCreate,
                         actor: User, request: Request, kind: str) -> V13Batch:
    require_role(actor, "lead")
    if not body.profile_revision_id and (body.profile_version != "s4-v1.3" or body.manual_version != "manual-v1.3"):
        raise ApiError(422, "PROFILE_NOT_REGISTERED", "只允许已登记的v1.3本地有限表单与手册版本；正式批准仍待外部确认")
    imported = await get_import(db, body.import_id, lock=True)
    await business_access(db, actor, imported.id)
    if imported.status == "RETURNED_TO_S2":
        raise ApiError(409, "RETURNED_TO_S2", "退回后的原批不能重新标为完成，请接收新S3来源")
    if NEW_IMPORT_FULL_DUAL and not imported.full_dual:
        raise ApiError(409, "LEGACY_UPGRADE_REQUIRED", "请在当前候选接入页将旧批次转入全量双标")
    if imported.full_dual:
        if not isinstance(body, ObservationBatchCreate):
            raise ApiError(409, "FULL_DUAL_REQUIRED", "全量双标须指定 A、B 两名不同人员")
        if body.parent_id or body.expanded_count is not None:
            raise ApiError(409, "FULL_DUAL_NO_EXPANSION", "全量双标不支持抽样或扩样")
    units = list((await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id, V13Unit.dataset == body.dataset))).all())
    if not units:
        raise ApiError(422, "DATASET_EMPTY", "来源中没有该数据集")
    scope = select(V13Batch).where(V13Batch.import_id == imported.id, V13Batch.dataset == body.dataset,
                                  V13Batch.workflow_kind == kind)
    last_round = await db.scalar(scope.with_only_columns(func.max(V13Batch.round)))
    if isinstance(body, ObservationBatchCreate) and not imported.full_dual and (
        body.unit_ids is not None or body.group_name is not None
    ):
        raise ApiError(422, "GROUPS_REQUIRE_FULL_DUAL", "仅新版全量双标支持拆组")
    explicit_group = isinstance(body, ObservationBatchCreate) and body.unit_ids is not None
    has_plan = await db.scalar(select(scope.where(V13Batch.state.notin_(["CANCELLED", "SUPERSEDED"])).exists()))
    if has_plan and not explicit_group and (not isinstance(body, ObservationBatchCreate) or not body.parent_id):
        raise ApiError(409, "BATCH_EXISTS", "该来源数据集已有此类计划，不能重复分发覆盖历史")
    store = store_for(request)
    profile = await approved_profile(db, body.profile_revision_id, body.dataset, store, legacy=not imported.full_dual) if body.profile_revision_id else None
    binding = bind_profile(profile) if profile else {}
    profile_version = profile.version if profile else body.profile_version
    manual_version = profile.manual_version if profile else body.manual_version
    selected = units
    ledger: dict[str, Any] = {"required_count": len(units), "actual_count": len(units), "shortfall": 0}
    parent = None
    retained: dict[str, Any] = {}
    incomplete: dict[str, Any] = {}
    if isinstance(body, ObservationBatchCreate):
        if body.carry_primary:
            if not imported.full_dual or not body.unit_ids or body.profile_revision_id:
                raise ApiError(422, "CARRYOVER_SCOPE_INVALID", "沿用记录须明确选题并保留原手册")
            inherited = read_carryover(imported, store).get("retained", {})
            originals = await original_assignments(db, store, imported, units)
            retained = {uid: inherited[uid] for uid in set(body.unit_ids) if uid in inherited}
            incomplete = {uid: originals[uid] for uid in set(body.unit_ids) if uid in originals and uid not in retained}
            if set(retained) | set(incomplete) != set(body.unit_ids) or any(row["user_id"] != body.annotator_a for row in [*retained.values(), *incomplete.values()]):
                raise ApiError(422, "CARRYOVER_SCOPE_INVALID", "本组选题须来自同一位原全量核实员")
        carried_user = await db.get(User, body.annotator_a) if retained or incomplete else await annotator(db, body.annotator_a)
        if not carried_user:
            raise ApiError(422, "CARRYOVER_SCOPE_INVALID", "原核实员身份缺失")
        users = [carried_user, await annotator(db, body.annotator_b)]
        if users[0].person_id == users[1].person_id:
            raise ApiError(422, "DISTINCT_PEOPLE_REQUIRED", "观测A/B须为两个不同真实人员")
        if imported.full_dual:
            available_ids = {unit.unit_id for unit in units}
            chosen = set(body.unit_ids) if body.unit_ids is not None else available_ids
            if body.unit_ids is not None and (len(chosen) != len(body.unit_ids) or not chosen <= available_ids):
                raise ApiError(422, "GROUP_SCOPE_INVALID", "题号须属于当前数据集，且同组内不能重复")
            current = await db.scalars(scope.where(V13Batch.state.notin_(["CANCELLED", "SUPERSEDED"])))
            shared = chosen.intersection(uid for plan in current for uid in plan.selected_ids)
            if shared:
                raise ApiError(409, "GROUP_SCOPE_OVERLAP", "题号已分派至其他组：" + "、".join(sorted(shared)[:10]))
            ledger = {
                "algorithm_version": domain.DUAL_GATE, "population_count": len(units),
                "required_count": len(chosen), "actual_count": len(chosen), "shortfall": 0,
                "selected_ids": sorted(chosen),
                **({"retained_primary": retained} if retained else {}),
                **({"incomplete_primary": incomplete} if incomplete else {}),
                **({"group_name": body.group_name.strip() if body.group_name and body.group_name.strip()
                    else f"第 {(last_round or 0) + 1} 组"} if explicit_group else {}),
            }
        else:
            ledger = domain.sample_units([store.read_json(unit.source_ref) for unit in units], body.seed)
        if body.parent_id:
            parent = await get_batch(db, body.parent_id)
            if parent.import_id != imported.id or parent.dataset != body.dataset or parent.workflow_kind != kind or not parent.quality_ref:
                raise ApiError(422, "EXPANSION_PARENT_INVALID", "扩样须关联已有实际观测报告的同来源数据集")
            if not body.expanded_count or body.expanded_count <= len(parent.selected_ids):
                raise ApiError(422, "EXPANSION_NOT_LARGER", "扩样数量须大于原范围，原κ不覆盖")
            target = min(body.expanded_count, len(units))
            remaining = sorted(set(unit.unit_id for unit in units) - set(parent.selected_ids),
                               key=lambda value: canonical_sha256([body.seed, value]))
            ledger = {**ledger, "selected_ids": parent.selected_ids + remaining[:max(0, target - len(parent.selected_ids))],
                      "required_count": body.expanded_count, "actual_count": target,
                      "shortfall": max(0, body.expanded_count - len(units)), "parent_id": parent.id}
        selected = [unit for unit in units if unit.unit_id in ledger["selected_ids"]]
        recipients = [(unit, user, seat) for unit in selected for user, seat in zip(users, ("A", "B"), strict=True)]
        scopes = {user.id: selected for user in users if not (retained or incomplete) or user.id != users[0].id}
    else:
        distribution = verification_recipients(selected, body)
        assignee_ids = dict.fromkeys([*body.assignee_ids, *body.unit_assignees.values()])
        users = [await annotator(db, user_id) for user_id in assignee_ids]
        assignees = {user.id: user for user in users}
        recipients = [(unit, assignees[distribution[unit.unit_id]], "V") for unit in selected]
        scopes = {}
        if body.unit_assignees:
            for unit, user, _ in recipients:
                scopes.setdefault(user.id, []).append(unit)
        else:
            scopes = {user.id: selected for user in users}
    for user in sorted(users, key=lambda value: value.person_id):
        if user.id in scopes:
            await assert_assignment_compatible(db, user, scopes[user.id], kind)
    batch = V13Batch(import_id=imported.id, dataset=body.dataset, workflow_kind=kind,
                     selected_ids=sorted(unit.unit_id for unit in selected), sample_ledger=ledger,
                     tasks_paused_at=parent.tasks_paused_at if parent else None,
                     profile_version=profile_version, manual_version=manual_version, **binding,
                     frozen_hash=frozen_hash(selected, profile_version, manual_version, binding=binding or None, full_dual=imported.full_dual),
                     creator_id=actor.id, round=(last_round or 0) + 1, parent_id=parent.id if parent else None,
                     state="REVIEW_OPEN" if retained or any(row.get("blind_id") for row in incomplete.values()) else "BLIND_OPEN")
    db.add(batch)
    await db.flush()
    for unit, user, seat in sorted(recipients, key=lambda row: row[0].unit_id):
        carry = retained.get(unit.unit_id) if seat == "A" else None
        resume = incomplete.get(unit.unit_id) if seat == "A" else None
        task = V13Assignment(batch_id=batch.id, unit_index_id=unit.id, user_id=user.id,
                             seat=seat, content_revision=unit.content_revision,
                             material_ref=unit.material_ref, gold_ref=unit.gold_ref,
                             phase="REVIEW" if carry else "BLIND", status="SEALED" if carry else "OPEN")
        db.add(task)
        if carry:
            await db.flush()
            await copy_primary(db, carry, task)
        elif resume:
            await db.flush()
            await restore_incomplete(db, store, resume, task)
    audit(db, request, actor.id, "V13_" + kind + "_PLANNED", batch.id, {"N": len(units), "n": len(selected), "frozen_hash": batch.frozen_hash})
    await db.flush()
    return batch



@router.post("/imports/{import_id}/resume-original-pairs")
async def resume_original_pairs(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    """Restore original owners and assign each owner's counterpart as B."""
    require_role(actor, "lead")
    imported = await get_import(db, import_id, lock=True)
    await business_access(db, actor, import_id)
    store = store_for(request)
    units = list(await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id)))
    if not imported.full_dual:
        await promote_primary(db, store, imported, units)
    if not imported.carryover_ref:
        raise ApiError(409, "CARRYOVER_NOT_AVAILABLE", "该来源没有可接续的原单人核实计划")
    original = await original_assignments(db, store, imported, units)
    if set(original) != {u.unit_id for u in units}:
        raise ApiError(409, "ORIGINAL_ASSIGNMENT_INCOMPLETE", "原计划未覆盖全部题目，请核对原分派")
    created = []
    for dataset in sorted({u.dataset for u in units}):
        mapping = {uid: row for uid,row in original.items() if row["dataset"] == dataset}
        owners = sorted({row["user_id"] for row in mapping.values()})
        if len(owners) != 2:
            raise ApiError(409, "ORIGINAL_PAIR_REQUIRED", "该题型原计划须有两名主核实员")
        plans = list(await db.scalars(select(V13Batch).where(
            V13Batch.import_id == imported.id, V13Batch.dataset == dataset,
            V13Batch.workflow_kind == "OBSERVATION",
            V13Batch.state.notin_(["SUPERSEDED", "CANCELLED"]),
        )))
        covered = {uid for plan in plans for uid in plan.selected_ids}
        for owner in owners:
            scope = sorted(uid for uid,row in mapping.items() if row["user_id"] == owner and uid not in covered)
            if not scope:
                continue
            other = next(person for person in owners if person != owner)
            body = ObservationBatchCreate(import_id=import_id, dataset=dataset, annotator_a=owner,
                annotator_b=other, unit_ids=scope, carry_primary=True, group_name="原核实员接续")
            batch = await prepare_batch(db, body, actor, request, "OBSERVATION")
            created.append({"id":batch.id,"count":len(scope)})
    audit(db, request, actor.id, "V13_ORIGINAL_PAIRS_RESUMED", import_id, {"groups":created})
    return {"groups":created,"original_count":len(original),
            "retained_count":len(read_carryover(imported, store).get("retained", {}))}


@router.post("/verification-batches", status_code=201)
async def create_verification(body: VerificationBatchCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    return await batch_view(db, await prepare_batch(db, body, actor, request, "VERIFICATION"), store_for(request))


@router.post("/observation-batches", status_code=201)
async def create_observation(body: ObservationBatchCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    return await batch_view(db, await prepare_batch(db, body, actor, request, "OBSERVATION"), store_for(request))


async def list_batches(kind: str, request: Request, actor: User, db: Db, offset: int, limit: int) -> dict[str, Any]:
    require_role(actor, "lead", "auditor", "arbitrator")
    hidden = await hidden_import_ids(db, actor)
    query = select(V13Batch).where(V13Batch.workflow_kind == kind, V13Batch.state != "CANCELLED",
                                  V13Batch.import_id.notin_(hidden))
    if NEW_IMPORT_FULL_DUAL:
        query = query.join(V13Import).where(V13Import.full_dual.is_(True))
        query = query.where(V13Batch.sample_ledger["algorithm_version"].as_string() == domain.DUAL_GATE)
    rows = (await db.scalars(query.order_by(V13Batch.created_at.desc()).offset(offset).limit(limit))).all()
    for row in rows:
        await mark_quality_exposure(db, actor, row)
    return {"items": [await batch_view(db, row, store_for(request)) for row in rows],
            "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.get("/verification-batches")
async def verification_batches(request: Request, actor: Actor, db: Db, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    return await list_batches("VERIFICATION", request, actor, db, offset, limit)


@router.get("/observation-batches")
async def observation_batches(request: Request, actor: Actor, db: Db, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    return await list_batches("OBSERVATION", request, actor, db, offset, limit)


@router.get("/batches/{batch_id}")
async def batch_detail(batch_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    batch = await get_batch(db, batch_id)
    await business_access(db, actor, batch.import_id)
    await mark_quality_exposure(db, actor, batch)
    return await batch_view(db, batch, store_for(request))


@router.delete("/batches/{batch_id}", status_code=204, response_class=Response)
async def delete_batch(batch_id: str, request: Request, actor: Actor, db: Db) -> Response:
    require_role(actor, "lead")
    batch = await get_batch(db, batch_id, lock=True, include_cancelled=True)
    await business_access(db, actor, batch.import_id)
    if batch.state != "CANCELLED":
        imported = await get_import(db, batch.import_id)
        await assert_cancellable(db, imported)
        child = select(V13Batch.id).where(V13Batch.parent_id == batch_id,
            V13Batch.state.notin_(["CANCELLED", "SUPERSEDED"])).exists()
        if await db.scalar(select(child)):
            raise ApiError(409, "RELATED_PLAN_ACTIVE", "还有计划依赖此轮，请先删除关联的后续计划。")
        store = store_for(request)
        if imported.full_dual and relabel_required(batch, store):
            raise ApiError(409, "RELABEL_CALIBRATION_REQUIRED", "异常封存轮次须按仲裁校准重标或退回")
        previous_state = batch.state
        await cancel_batches(db, [batch])
        for issue in await db.scalars(select(V13Issue).where(
            V13Issue.import_id == imported.id, V13Issue.status == "OPEN"
        )):
            if store.read_json(issue.record_ref).get("pair_case", {}).get("batch_id") == batch.id:
                issue.status, issue.resolver_id = "RESOLVED", actor.id
                issue.resolution_ref = store.put_json({"reason": "所属双标计划已撤销", "batch_id": batch.id})
        audit(db, request, actor.id, "V13_BATCH_CANCELLED", batch_id, {"previous_state": previous_state})
    return Response(status_code=204)


@router.put("/batches/{batch_id}/task-pause")
async def set_batch_task_pause(batch_id: str, body: TaskPauseInput, request: Request,
                               actor: Actor, db: Db) -> dict[str, str | None]:
    require_role(actor, "lead")
    batch = await get_batch(db, batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    return set_task_pause(db, request, actor, batch, "BATCH", body.paused)


@router.get("/batches/{batch_id}/assignment-report", response_class=Response,
            responses={200: {"content": {"text/markdown": {"schema": {"type": "string"}}}}})
async def download_assignment_report(batch_id: str, request: Request, actor: Actor, db: Db) -> Response:
    require_role(actor, "lead", "auditor")
    batch = await get_batch(db, batch_id)
    await lock_operator_exposure(db, actor, batch.import_id)
    imported = await get_import(db, batch.import_id)
    report = await assignment_report(db, store_for(request), batch, imported)
    audit(db, request, actor.id, "V13_ASSIGNMENT_REPORT_DOWNLOADED", batch.id)
    return Response(report, media_type="text/markdown", headers={
        "Content-Disposition": f'attachment; filename="s4-assignments-{batch.id}.md"',
        "Cache-Control": "no-store",
    })


async def mark_quality_exposure(db: Db, actor: User, batch: V13Batch) -> None:
    if batch.quality_ref:
        await lock_operator_exposure(db, actor, batch.import_id)
        for unit in (await db.scalars(select(V13Unit).where(V13Unit.import_id == batch.import_id,
                V13Unit.unit_id.in_(batch.selected_ids)))).all():
            mark_exposure(db, actor, unit, None, "BATCH_QUALITY_READ")


@router.post("/batches/{batch_id}/new-round", status_code=201)
async def new_round(batch_id: str, body: NewRoundInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    previous = await get_batch(db, batch_id, lock=True)
    imported = await get_import(db, previous.import_id)
    await business_access(db, actor, imported.id)
    store = store_for(request)
    relabel = imported.full_dual and relabel_required(previous, store)
    replacement_profile = None
    if body.profile_revision_id:
        from ..domain.profiles_v13 import specialized_handoff
        if not imported.full_dual or body.profile_revision_id == previous.profile_revision_id:
            raise ApiError(422, "SPECIALIZED_PROFILE_REQUIRED", "请选择本题型的新批准配置")
        replacement_profile = await approved_profile(db, body.profile_revision_id, previous.dataset, store)
        if not relabel and not specialized_handoff(previous.dataset, store.read_json(replacement_profile.approval_ref or {})):
            raise ApiError(422, "SPECIALIZED_PROFILE_REQUIRED", "新配置须包含正式专项交接依据")
        if batch_specialized_approval(previous, store) and not relabel:
            raise ApiError(409, "NEW_ROUND_NOT_ALLOWED", "已有有效专项依据的已完成轮次不能覆盖")
    if await handoff_locked(db, imported.id):
        raise ApiError(409, "HANDOFF_LOCKED", "交接后的批次须使用关联新版")
    calibration_links = await require_calibrated_round(
        db, store, previous, replacement_profile.manual_version if replacement_profile else previous.manual_version
    ) if relabel else {}
    if previous.state == "OBSERVED" and not relabel and not replacement_profile:
        raise ApiError(409, "NEW_ROUND_NOT_ALLOWED", "已完成批次不能更换原始判断")
    if imported.status == "RETURNED_TO_S2" or previous.state in {"SUPERSEDED", "CANCELLED", "RETURNED_TO_S2", "VERIFICATION_SEALED"}:
        raise ApiError(409, "NEW_ROUND_NOT_ALLOWED", "已终止、完成或退回批次不能借换人清除历史质量结论")
    await assert_frozen_profile(db, previous, store_for(request))
    if previous.profile_revision_id and not replacement_profile:
        await approved_profile(db, previous.profile_revision_id, previous.dataset, store_for(request), legacy=not imported.full_dual)
    if not body.reason.strip():
        raise ApiError(422, "REASON_REQUIRED", "须记录完整新轮原因")
    if previous.workflow_kind == "OBSERVATION":
        if not body.annotator_a or not body.annotator_b or body.assignee_ids:
            raise ApiError(422, "DISTINCT_PEOPLE_REQUIRED", "观测新轮须指定完整A/B，不复用原人封存")
        users = [await annotator(db, body.annotator_a), await annotator(db, body.annotator_b)]
        if users[0].person_id == users[1].person_id:
            raise ApiError(422, "DISTINCT_PEOPLE_REQUIRED", "A/B必须为不同真实人员")
        seats = [(users[0], "A"), (users[1], "B")]
    else:
        if not body.assignee_ids or body.annotator_a or body.annotator_b:
            raise ApiError(422, "ANNOTATOR_REQUIRED", "主核实新轮须指定全量核实人员")
        users = [await annotator(db, value) for value in dict.fromkeys(body.assignee_ids)]
        seats = [(user, "V") for user in users]
    units = list((await db.scalars(select(V13Unit).where(V13Unit.import_id == previous.import_id,
        V13Unit.unit_id.in_(previous.selected_ids)).order_by(V13Unit.unit_id))).all())
    if imported.full_dual and any(unit.final_revision for unit in units):
        raise ApiError(409, "FINAL_REVISION_EXISTS", "本轮已有最终修订，须通过关联新版来源继续作业")
    if await db.scalar(select(V13Revision.id).where(V13Revision.unit_index_id.in_([unit.id for unit in units]),
            V13Revision.status == "PENDING").limit(1)):
        raise ApiError(409, "REVISION_PENDING", "先处理当前候选复验，再切换主核实签名轮次")
    for user in sorted(users, key=lambda value: value.person_id):
        await assert_assignment_compatible(db, user, units, previous.workflow_kind)
    active = list((await db.scalars(select(V13Batch).where(V13Batch.import_id == previous.import_id,
        V13Batch.dataset == previous.dataset, V13Batch.workflow_kind == previous.workflow_kind,
        V13Batch.state.notin_(["SUPERSEDED", "CANCELLED"])))).all())
    replacing_expansion = bool(previous.parent_id and previous.sample_ledger.get("purpose") != "REPLACEMENT")
    if imported.full_dual or replacing_expansion:
        active = [row for row in active if row.id == previous.id]
    # Replacing a complete scope also terminates unfinished expansion branches;
    # no partial old/new people pairs are carried into the fresh round.
    if any(row.state == "RETURNED_TO_S2" for row in active):
        raise ApiError(409, "RETURNED_TO_S2", "失败范围必须退S2，不能换轮洗掉原κ")
    last_round = await db.scalar(select(func.max(V13Batch.round)).where(V13Batch.import_id == previous.import_id,
        V13Batch.dataset == previous.dataset, V13Batch.workflow_kind == previous.workflow_kind))
    store = store_for(request)
    revision_map = ({unit.unit_id: unit.final_revision or unit.content_revision for unit in units}
                    if previous.workflow_kind == "VERIFICATION" else previous.sample_ledger.get("revision_map", {}))
    inherited_ledger = {key:value for key,value in previous.sample_ledger.items() if key != "retained_primary"}
    binding = bind_profile(replacement_profile) if replacement_profile else (profile_binding(previous) or {})
    profile_version = replacement_profile.version if replacement_profile else previous.profile_version
    manual_version = replacement_profile.manual_version if replacement_profile else previous.manual_version
    fresh = V13Batch(import_id=previous.import_id, dataset=previous.dataset,
        workflow_kind=previous.workflow_kind, selected_ids=list(previous.selected_ids),
        tasks_paused_at=previous.tasks_paused_at,
        sample_ledger={**inherited_ledger, "purpose": "EXPANSION" if replacing_expansion else "REPLACEMENT",
                       "replaces_batch_id": previous.id,
                       "revision_map": revision_map},
        profile_version=profile_version, manual_version=manual_version,
        **binding,
        frozen_hash=frozen_hash(units, profile_version, manual_version, revision_map, binding or None, full_dual=imported.full_dual),
        creator_id=actor.id, round=(last_round or 0) + 1,
        parent_id=previous.id)
    db.add(fresh)
    await db.flush()
    old_tasks = (await db.scalars(select(V13Assignment).where(V13Assignment.batch_id.in_([row.id for row in active]),
        V13Assignment.active.is_(True)))).all()
    for old_task in old_tasks:
        old_task.active = False
    for old_batch in active:
        old_batch.state = "SUPERSEDED"
    active_ids = {row.id for row in active}
    for issue in await db.scalars(select(V13Issue).where(
        V13Issue.import_id == imported.id, V13Issue.status == "OPEN")):
        record = store.read_json(issue.record_ref)
        if record.get("pair_case", {}).get("batch_id") in active_ids:
            issue.status, issue.resolver_id = "RESOLVED", actor.id
            issue.resolution_ref = store.put_json({"reason": "标注轮次已替换", "new_batch_id": fresh.id})
    for index, unit in enumerate(units):
        # 规范 §3.2: 题面按轮次在原文与 paraphrase 间轮换，新轮需重新投影盲标材料。
        source_ref = unit.final_ref if previous.workflow_kind == "VERIFICATION" and unit.final_ref else unit.source_ref
        material, gold = split_unit(store.read_json(source_ref), fresh.round)
        material_ref, gold_ref = store.put_json(material), store.put_json(gold)
        for user, seat in seats if previous.workflow_kind == "OBSERVATION" else [seats[index % len(seats)]]:
            db.add(V13Assignment(batch_id=fresh.id, unit_index_id=unit.id, user_id=user.id, seat=seat,
                content_revision=revision_map.get(unit.unit_id, unit.content_revision),
                material_ref=material_ref, gold_ref=gold_ref))
    db.add(V13QualityAction(batch_id=fresh.id, kind="NEW_ROUND", actor_id=actor.id,
        record_ref=store_for(request).put_json({"reason": body.reason, "previous_batch_id": previous.id,
                                               "new_batch_id": fresh.id, "scope": list(previous.selected_ids),
                                               **calibration_links}),
        related_batch_id=previous.id))
    audit(db, request, actor.id, "V13_NEW_ROUND", fresh.id, {"previous_batch_id": previous.id})
    await db.flush()
    return await batch_view(db, fresh, store_for(request))


def visible_task_rows(user_id: str, workflow_kind: str | None) -> Select[tuple[V13Assignment, V13Batch, V13Import]]:
    query = select(V13Assignment, V13Batch, V13Import).join(V13Batch, V13Batch.id == V13Assignment.batch_id).join(
        V13Import, V13Import.id == V13Batch.import_id).where(
        V13Assignment.user_id == user_id, V13Assignment.active.is_(True), V13Batch.state != "CANCELLED",
        V13Import.status != "CANCELLED", V13Batch.tasks_paused_at.is_(None), V13Import.tasks_paused_at.is_(None),
    )
    if NEW_IMPORT_FULL_DUAL:
        query = query.where(V13Import.full_dual.is_(True))
    if workflow_kind:
        query = query.where(V13Batch.workflow_kind == workflow_kind)
    return query


@router.get("/imports/{import_id}/assignment-eligibility")
async def assignment_eligibility_report(import_id: str, actor: Actor, db: Db,
                                        dataset: str | None = None,
                                        workflow_kind: str = "OBSERVATION") -> dict[str, Any]:
    """Plan-time preflight: which annotators are still eligible for a first blind pass."""
    require_role(actor, "lead", "auditor")
    imported = await get_import(db, import_id)
    query = select(V13Unit).where(V13Unit.import_id == imported.id)
    if dataset:
        query = query.where(V13Unit.dataset == dataset)
    units = list((await db.scalars(query)).all())
    people = list(await db.scalars(select(User).where(User.deleted_at.is_(None)).order_by(User.username)))
    items = []
    for user in people:
        if not user.active or "annotator" not in user.roles or "admin" in user.roles:
            continue
        result = await assignment_eligibility(db, user, units, workflow_kind)
        items.append({"id": user.id, "display_name": user.display_name,
                      "person_id": user.person_id, "username": user.username, **result})
    return {"items": items, "dataset": dataset, "workflow_kind": workflow_kind, "unit_count": len(units)}


@router.get("/annotator-progress")
async def annotator_progress(actor: Actor, db: Db, user_id: str | None = None) -> dict[str, Any]:
    """Only assignment metadata. Count each active seat once, regardless of edits."""
    require_role(actor, "lead")
    hidden = await hidden_import_ids(db, actor)
    people: dict[str, dict[str, Any]] = {u.id: {"id": u.id, "username": u.username, "name": u.display_name,
                     "active": u.active, "groups": []}
              for u in await db.scalars(select(User).where(User.deleted_at.is_(None)).order_by(User.username))
              if "annotator" in u.roles and (user_id is None or user_id == u.id)}
    sealed = select(
        V13Submission.assignment_id,
        func.max(V13Submission.created_at).filter(V13Submission.phase == "BLIND").label("blind"),
        func.max(V13Submission.created_at).filter(V13Submission.phase == "REVIEW").label("review"),
    ).group_by(V13Submission.assignment_id).subquery()
    issue = select(V13Issue.id).where(V13Issue.unit_index_id == V13Assignment.unit_index_id,
                                      V13Issue.status == "OPEN").exists()
    query = (select(V13Assignment.user_id, V13Batch.id, V13Import.batch_id, V13Import.source_revision,
                    V13Import.mode, V13Batch.dataset, V13Batch.round, V13Assignment.seat, V13Unit.unit_id,
                    sealed.c.blind, sealed.c.review, or_(V13Import.tasks_paused_at.is_not(None),
                    V13Batch.tasks_paused_at.is_not(None), issue))
             .select_from(V13Assignment).join(V13Batch, V13Batch.id == V13Assignment.batch_id)
             .join(V13Import, V13Import.id == V13Batch.import_id)
             .join(V13Unit, V13Unit.id == V13Assignment.unit_index_id)
             .outerjoin(sealed, sealed.c.assignment_id == V13Assignment.id)
             .where(V13Assignment.user_id.in_(people.keys()), V13Assignment.active.is_(True),
                    V13Assignment.status != "CANCELLED", V13Import.full_dual.is_(True),
                    V13Import.status.not_in(["CANCELLED", "RETURNED_TO_S2"]),
                    V13Batch.state.not_in(["SUPERSEDED", "CANCELLED", "RETURNED_TO_S2"]),
                    V13Import.id.not_in(hidden), or_(V13Import.parent_import_id.is_(None),
                                                   V13Import.parent_import_id.not_in(hidden)))
             .order_by(V13Batch.created_at.desc(), V13Unit.unit_id))
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for uid, bid, source, revision, mode, dataset, round_no, seat, unit, blind, review, paused in await db.execute(query):
        key = uid, bid, seat
        if key not in groups:
            groups[key] = {"id": bid, "batch": source, "revision": revision, "dataset": dataset,
                           "mode": mode, "round": round_no, "seat": seat, "total": 0, "blind": 0,
                           "done": 0, "paused": 0, "tasks": []}
            people[uid]["groups"].append(groups[key])
        group = groups[key]
        group["total"] += 1
        group["blind"] += int(blind is not None)
        group["done"] += int(review is not None)
        group["paused"] += int(bool(paused) and review is None)
        if user_id:
            group["tasks"].append({"unit": unit, "blind": blind, "review": review, "paused": paused})
    return {"items": list(people.values())}


@router.get("/me/task-batches")
async def task_batches(actor: Actor, db: Db, workflow_kind: Literal["VERIFICATION", "OBSERVATION"] | None = None,
                       offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    require_role(actor, "annotator")
    first_assigned = func.min(V13Batch.created_at)
    query = visible_task_rows(actor.id, workflow_kind).with_only_columns(
        V13Import.id, V13Import.batch_id, V13Import.source_revision, first_assigned,
        func.count(V13Assignment.id), func.count(V13Assignment.id).filter(V13Assignment.status == "OPEN"),
    ).group_by(V13Import.id, V13Import.batch_id, V13Import.source_revision)
    rows = (await db.execute(query.order_by(first_assigned, V13Import.id).offset(offset).limit(limit))).all()
    return {"items": [{"import_id": identity, "source_batch_id": source, "source_revision": revision,
                      "first_assigned_at": assigned.isoformat(), "total_tasks": count, "open_tasks": open_count}
                     for identity, source, revision, assigned, count, open_count in rows],
            "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.get("/me/tasks")
async def tasks(actor: Actor, db: Db, workflow_kind: Literal["VERIFICATION", "OBSERVATION"] | None = None,
                import_id: str | None = None, offset: int = Query(0, ge=0),
                limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    require_role(actor, "annotator")
    query = visible_task_rows(actor.id, workflow_kind)
    if import_id:
        query = query.where(V13Import.id == import_id)
    paused = select(V13Issue.id).where(V13Issue.unit_index_id == V13Unit.id, V13Issue.status == "OPEN").exists()
    listing = query.join(V13Unit, V13Unit.id == V13Assignment.unit_index_id).add_columns(V13Unit, paused)
    rows = (await db.execute(listing.order_by(V13Assignment.created_at, V13Assignment.id).offset(offset).limit(limit))).all()
    return {"items": [{**await task_view(db, assignment, batch, unit, paused=material_paused),
                       "source_batch_id": imported.batch_id, "source_revision": imported.source_revision,
                       "full_dual": imported.full_dual}
                      for assignment, batch, imported, unit, material_paused in rows],
            "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.get("/assignments/{assignment_id}")
async def task_detail(assignment_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    assignment, batch, unit = await own_task(db, actor, assignment_id)
    store = store_for(request)
    result = await task_view(db, assignment, batch, unit)
    prior = batch.sample_ledger.get("incomplete_primary", {}).get(unit.unit_id) if assignment.seat == "A" else None
    if prior and prior["user_id"] == actor.id:
        result["original_primary"] = {
            "review": store.read_json(prior["review_ref"]) if prior.get("review_ref") else None,
            "review_draft": store.read_json(prior["review_draft_ref"]) if prior.get("review_draft_ref") else None,
        }
    if batch.profile_revision_id:
        await assert_frozen_profile(db, batch, store)
        snapshot = frozen_profile_snapshot(batch, store)
        result["profile_guidance"] = {key: snapshot[key] for key in ("title", "instructions", "manual_version", "manual_text")}
        result["profile_guidance"]["snapshot_sha256"] = batch.profile_hash
        if vocabulary := batch_vocabulary(batch, store):
            result["vocabulary"] = vocabulary
    result["material"] = store.read_json(assignment.material_ref)
    result["full_dual"] = batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE
    if unit.dataset == "QA-D6" and result["full_dual"] and not result.get("vocabulary"):
        result["vocabulary"] = {**domain.EXTRACTION_V17, "sha256": canonical_sha256(domain.EXTRACTION_V17)}
    result["material"]["dataset"] = unit.dataset
    if unit.dataset.startswith("SEC-") and assignment.phase == "BLIND":
        # Previously frozen v1.7 material may contain the ACL decision.
        result["material"], _ = split_unit(result["material"], batch.round)
    if result["full_dual"] and unit.dataset in {"QA-D1", "QA-D2", "QA-D5"}:
        result["material"]["contexts"].sort(key=lambda doc: canonical_sha256(
            [assignment.id, assignment.content_revision, doc["doc_id"]]))
    result["draft"] = await read_draft(db, store, assignment.id, assignment.phase)
    submissions = {row.phase: row for row in await db.scalars(current_submissions([assignment.id]))}
    blind, own = submissions.get("BLIND"), submissions.get(assignment.phase)
    result["own_submission"] = store.read_json(own.payload_ref) if own else None
    if result["full_dual"]:
        result["sealed_at"] = own.created_at.isoformat() if own else None
        if unit.unit_id in batch.selected_ids:
            result["position"] = [batch.selected_ids.index(unit.unit_id) + 1, len(batch.selected_ids)]
    if assignment.phase == "REVIEW":
        if not blind:
            raise ApiError(409, "INDEPENDENT_RECORD_MISSING", "独立封存引用缺失，不能展示草案")
        if result["full_dual"]:
            await lock_scope(db, "v13-person:" + actor.person_id)
            if set(unit.family_keys).intersection(await review_blocked_family_keys(db, actor)):
                result.update(phase="BLIND", status="SEALED", draft=None, family_pending=True,
                              own_submission=store.read_json(blind.payload_ref), sealed_at=blind.created_at.isoformat())
                return result
        else:
            await assert_review_visible(db, actor, unit)
        review_material = store.read_json(assignment.gold_ref)
        result["gold"] = review_material.get("gold", {})
        result["material"].update({key: value for key, value in review_material.items() if key != "gold"})
        result["points"] = [{"point_key": f"P{i+1:03d}", "text": value} for i, value in enumerate(result["gold"].get("answer_points", []))]
        result["own_blind"] = store.read_json(blind.payload_ref)
        if own and assignment.status == "SEALED":
            result["own_submission_id"] = own.id
            result["own_submission_version"] = own.version
            result["review_edit_block"] = await review_edit_block(db, assignment, batch)
        mark_exposure(db, actor, unit, assignment.id, "REVIEW_READ")
    return result


@router.get("/assignments/{assignment_id}/availability", status_code=204, response_class=Response)
async def assignment_availability(assignment_id: str, actor: Actor, db: Db) -> Response:
    row = (await db.execute(select(V13Batch.state, V13Batch.tasks_paused_at, V13Import.tasks_paused_at)
        .join(V13Assignment, V13Assignment.batch_id == V13Batch.id)
        .join(V13Import, V13Import.id == V13Batch.import_id)
        .where(V13Assignment.id == assignment_id, V13Assignment.user_id == actor.id))).one_or_none()
    if row is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    state, plan_pause, source_pause = row
    if state == "CANCELLED":
        raise plan_cancelled()
    if plan_pause or source_pause:
        raise task_paused()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("/assignments/{assignment_id}/next")
async def next_assignment(assignment_id: str, actor: Actor, db: Db) -> dict[str, str | None]:
    current, batch, _ = await own_task(db, actor, assignment_id)
    imported = await get_import(db, batch.import_id)
    if imported.status == "RETURNED_TO_S2" or batch.state in {"RETURNED_TO_S2", "CANCELLED", "SUPERSEDED"}:
        return {"assignment_id": None}

    paused = select(V13Issue.id).where(
        V13Issue.unit_index_id == V13Assignment.unit_index_id, V13Issue.status == "OPEN",
    ).exists()
    before_current = or_(
        V13Assignment.created_at < current.created_at,
        (V13Assignment.created_at == current.created_at) & (V13Assignment.id < current.id),
    )
    query = select(V13Assignment.id, V13Assignment.phase, V13Unit.family_keys).join(
        V13Unit, V13Unit.id == V13Assignment.unit_index_id,
    ).where(
        V13Assignment.user_id == actor.id,
        V13Assignment.batch_id == batch.id,
        V13Assignment.id != current.id,
        V13Assignment.active.is_(True),
        V13Assignment.status == "OPEN",
        ~paused,
    ).order_by(case((before_current, 1), else_=0), V13Assignment.created_at, V13Assignment.id)
    blocked: set[str] | None = None
    for candidate_id, phase, candidate_family in await db.execute(query):
        if phase == "REVIEW":
            if blocked is None:
                blocked = await review_blocked_family_keys(db, actor)
            if blocked.intersection(candidate_family):
                continue
        return {"assignment_id": candidate_id}
    return {"assignment_id": None}


@router.patch("/assignments/{assignment_id}/draft")
async def save_draft(assignment_id: str, body: DraftInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    assignment, batch, unit = await own_task(db, actor, assignment_id, lock=True)
    await assert_task_writable(db, assignment, batch, unit, body.phase, store_for(request))
    draft = await db.scalar(select(V13Draft).where(V13Draft.assignment_id == assignment.id, V13Draft.phase == body.phase))
    if (draft.version if draft else 0) != body.version:
        raise ApiError(409, "DRAFT_VERSION_CONFLICT", "服务器草稿版本已变化，请刷新后合并")
    ref = store_for(request).put_json(body.payload)
    if draft:
        draft.payload_ref, draft.version = ref, draft.version + 1
    else:
        draft = V13Draft(assignment_id=assignment.id, phase=body.phase, version=1, payload_ref=ref)
        db.add(draft)
    return {"version": draft.version, "payload": body.payload}


@router.post("/assignments/{assignment_id}/submit")
async def submit(assignment_id: str, body: SubmitInput, request: Request, actor: Actor, db: Db,
                 idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=160)) -> Any:
    assignment, batch, unit = await own_task(db, actor, assignment_id, lock=True)
    if NEW_IMPORT_FULL_DUAL and not (await get_import(db, batch.import_id)).full_dual:
        raise ApiError(409, "LEGACY_UPGRADE_REQUIRED", "旧作业已停止，请由运营接续为全量双标")
    store = store_for(request)
    payload_hash = canonical_sha256(body.payload)
    amending = body.base_submission_id is not None
    if amending and body.phase != "REVIEW":
        raise ApiError(409, "PHASE_CONFLICT", "只有复核封存记录可以提交修改")
    history = select(V13Submission).where(
        V13Submission.assignment_id == assignment.id, V13Submission.phase == body.phase,
    )
    replay = await db.scalar(history.where(V13Submission.idempotency_key == idempotency_key))
    if replay:
        if replay.payload_hash != payload_hash or (replay.version > 1) != amending:
            raise ApiError(409, "SEALED_SUBMISSION_CONFLICT", "相同提交请求须使用相同内容")
        if amending:
            previous = await db.scalar(history.with_only_columns(V13Submission.id)
                                       .where(V13Submission.version == replay.version - 1))
            if body.base_submission_id != previous:
                raise ApiError(409, "REVIEW_VERSION_CONFLICT", "重复提交时须使用原复核版本")
        return {"id": replay.id, "payload_hash": replay.payload_hash, "status": "SEALED"}
    old = await db.scalar(history.order_by(V13Submission.version.desc()).limit(1))
    version = 1
    if amending:
        if old is None or old.id != body.base_submission_id:
            raise ApiError(409, "REVIEW_VERSION_CONFLICT", "复核作答已有更新，请刷新后再修改")
        if block := await review_edit_block(db, assignment, batch):
            raise ApiError(409, "REVIEW_EDIT_LOCKED", block)
        await assert_frozen_profile(db, batch, store)
        version = old.version + 1
    elif old:
        raise ApiError(409, "SEALED_SUBMISSION_CONFLICT", "已有封存记录，请通过修改复核作答提交新版本")
    if not assignment.active:
        late = await db.scalar(select(V13LateSubmission).where(V13LateSubmission.assignment_id == assignment.id,
                                    V13LateSubmission.idempotency_key == idempotency_key))
        if late and late.payload_hash != payload_hash:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "同一幂等键内容不同")
        if not late:
            late = V13LateSubmission(assignment_id=assignment.id, actor_id=actor.id,
                                     payload_ref=store.put_json(body.payload), payload_hash=payload_hash,
                                     idempotency_key=idempotency_key)
            db.add(late)
            await db.flush()
        return JSONResponse(status_code=409, content={"error_code": "ASSIGNMENT_REPLACED", "history_id": late.id,
                                                       "message": "迟到提交已作为无效历史保存，不计当前完成", "request_id": request.state.request_id})
    if not amending:
        await assert_task_writable(db, assignment, batch, unit, body.phase, store)
        draft_version = await db.scalar(select(V13Draft.version).where(
            V13Draft.assignment_id == assignment.id, V13Draft.phase == body.phase))
        if (body.draft_version is not None or batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE) and (
                (body.draft_version or 0) != (draft_version or 0)):
            raise ApiError(409, "DRAFT_VERSION_CONFLICT", "封存前请合并服务器上的新版草稿")
    if body.content_revision != assignment.content_revision or body.profile_version != batch.profile_version:
        raise ApiError(409, "FROZEN_VERSION_CONFLICT", "提交内容或规则版本与冻结任务不符")
    if body.phase == "BLIND":
        await assert_unexposed(db, actor, [unit])
        if not isinstance(body.payload.get("answer"), str) or not body.payload["answer"].strip() or not isinstance(body.payload.get("reason"), str) or not body.payload["reason"].strip():
            raise ApiError(422, "INDEPENDENT_ANSWER_REQUIRED", "独立判断和依据均为必填")
        allowed = {"answer", "reason", "extraction"}
        if batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE and unit.dataset == "QA-D1":
            allowed.update({"facts", "question_quality"})
            domain.validate_blind_facts(store.read_json(assignment.material_ref), body.payload)
        if set(body.payload) - allowed:
            raise ApiError(422, "INDEPENDENT_PAYLOAD_INVALID", "独立阶段不能提交草案复核字段")
    else:
        await assert_review_visible(db, actor, unit)
        frozen_unit = {**store.read_json(assignment.material_ref), **store.read_json(assignment.gold_ref)}
        dual = batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE
        frozen_unit["dataset"] = unit.dataset
        payload = dict(body.payload)
        if dual and unit.dataset == "QA-D1":
            blind = await db.scalar(select(V13Submission).where(
                V13Submission.assignment_id == assignment.id, V13Submission.phase == "BLIND"))
            if not blind:
                raise ApiError(409, "INDEPENDENT_RECORD_MISSING", "缺少独立判断")
            domain.validate_fact_decisions(frozen_unit, store.read_json(blind.payload_ref), payload)
        vocab = batch_vocabulary(batch, store)
        if dual and unit.dataset == "QA-D6":
            vocab = vocab or domain.EXTRACTION_V17
        domain.validate_review(frozen_unit, payload, vocab, full_dual=dual)
        if body.payload.get("workflow_kind") != batch.workflow_kind:
            raise ApiError(422, "WORKFLOW_KIND_MISMATCH", "主核实与观测记录不能互相冒用")
    sealed = V13Submission(assignment_id=assignment.id, phase=body.phase,
                            payload_ref=store.put_json(body.payload), payload_hash=payload_hash,
                            idempotency_key=idempotency_key, version=version)
    db.add(sealed)
    assignment.status = "SEALED"
    await db.flush()
    if body.phase == "BLIND" and batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE:
        # Each seat advances independently. The other seat's assignment is never updated.
        assignment.phase, assignment.status = "REVIEW", "OPEN"
        batch.state = "REVIEW_OPEN"
        audit(db, request, actor.id, "V13_PERSONAL_REVIEW_OPENED", assignment.id)
    if body.phase == "BLIND" and batch.workflow_kind == "VERIFICATION":
        await main_release(db, batch)
    if body.phase == "REVIEW" and batch.workflow_kind == "VERIFICATION":
        await verification_record(db, store, unit, actor, assignment, body.payload, assignment.content_revision,
                                  submission_version=version)
        if not amending:
            all_tasks = (await db.scalars(select(V13Assignment).where(V13Assignment.batch_id == batch.id, V13Assignment.active.is_(True)))).all()
            if all(row.phase == "REVIEW" and row.status == "SEALED" for row in all_tasks):
                batch.state = "VERIFICATION_SEALED"
    if body.phase == "REVIEW" and batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE:
        decision = await pair_result(db, store, batch, unit, actor)
        if decision:
            db.add(V13QualityAction(batch_id=batch.id, kind="PAIR_COMPARED", actor_id=actor.id,
                record_ref=store.put_json({"unit_id": unit.unit_id, "unit_index_id": unit.id, "outcome": decision})))
            audit(db, request, actor.id, "V13_PAIR_COMPARED", unit.id, {"batch_id": batch.id, "decision": decision})
    if amending:
        audit(db, request, actor.id, "V13_REVIEW_AMENDED", sealed.id, {
            "base_submission_id": body.base_submission_id, "version": version, "payload_hash": payload_hash,
        })
    else:
        audit(db, request, actor.id, "V13_" + body.phase + "_SEALED", sealed.id, {"payload_hash": payload_hash, "workflow_kind": batch.workflow_kind})
    return {"id": sealed.id, "payload_hash": payload_hash, "status": "SEALED"}


@router.post("/observation-batches/{batch_id}/release-review")
async def release_review(batch_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    batch = await get_batch(db, batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    await assert_frozen_profile(db, batch, store_for(request))
    if batch.workflow_kind != "OBSERVATION":
        raise ApiError(422, "OBSERVATION_REQUIRED", "统一屏障仅属于观测支路")
    if batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE:
        # Compatibility for clients which still call the old release endpoint.
        return await batch_view(db, batch, store_for(request))
    if batch.state == "REVIEW_OPEN":
        return await batch_view(db, batch, store_for(request))
    if batch.state != "BLIND_OPEN":
        raise ApiError(409, "PHASE_CONFLICT", "当前观测轮不能释放复核")
    rows = (await db.scalars(select(V13Assignment).where(V13Assignment.batch_id == batch.id, V13Assignment.active.is_(True)))).all()
    sealed = set((await db.scalars(select(V13Submission.assignment_id).where(V13Submission.assignment_id.in_([row.id for row in rows]), V13Submission.phase == "BLIND"))).all())
    if not rows or len(rows) != len(batch.selected_ids) * 2 or any(row.id not in sealed for row in rows):
        raise ApiError(409, "OBSERVATION_BARRIER_INCOMPLETE", "本观测批所有A/B独立封存后才能统一复核")
    for row in rows:
        unit = await db.get(V13Unit, row.unit_index_id)
        if unit and await db.scalar(select(V13Issue.id).where(V13Issue.unit_index_id == unit.id, V13Issue.status == "OPEN").limit(1)):
            raise ApiError(409, "MATERIAL_BLOCKED", "观测材料工单未解决")
        row.phase, row.status = "REVIEW", "OPEN"
    batch.state = "REVIEW_OPEN"
    audit(db, request, actor.id, "V13_OBSERVATION_RELEASED", batch.id)
    return await batch_view(db, batch, store_for(request))


@router.post("/observation-batches/{batch_id}/observe")
async def observe(batch_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    batch = await get_batch(db, batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    await assert_frozen_profile(db, batch, store_for(request))
    store = store_for(request)
    if batch.quality_ref:
        existing: dict[str, Any] = store.read_json(batch.quality_ref)
        return existing
    if batch.workflow_kind != "OBSERVATION" or batch.state != "REVIEW_OPEN":
        raise ApiError(409, "OBSERVATION_NOT_READY", "观测复核尚未开放或当前轮不可统计")
    rows = (await db.scalars(select(V13Assignment).where(V13Assignment.batch_id == batch.id, V13Assignment.active.is_(True)))).all()
    submissions = (await db.scalars(current_submissions([row.id for row in rows]).where(V13Submission.phase == "REVIEW"))).all()
    by_assignment = {row.assignment_id: row for row in submissions}
    imported = await get_import(db, batch.import_id)
    dual = imported.full_dual
    users = {u.id: u for u in (await db.scalars(select(User).where(
        User.id.in_({row.user_id for row in rows})))).all()}
    if dual:
        units = (await db.scalars(select(V13Unit).where(
            V13Unit.import_id == imported.id, V13Unit.dataset == batch.dataset,
            V13Unit.unit_id.in_(batch.selected_ids)))).all()
        blind = (await db.scalars(current_submissions(list(by_assignment)).where(V13Submission.phase == "BLIND"))).all()
        if (batch.sample_ledger.get("algorithm_version") != domain.DUAL_GATE
                or sorted(batch.selected_ids) != sorted(unit.unit_id for unit in units)
                or len(blind) != len(rows) or len(users) != 2 or len({u.person_id for u in users.values()}) != 2
                or any(len({r.user_id for r in rows if r.seat == seat}) != 1 for seat in ("A", "B"))):
            raise ApiError(409, "FULL_DUAL_INVALID", "双标范围、人员或独立封存不完整")
    if len(rows) != 2 * len(batch.selected_ids) or len(submissions) != len(rows):
        raise ApiError(409, "OBSERVATION_PAIRS_INCOMPLETE", "全部同版本A/B复核完成后才生成正式原始观测")
    a: list[str] = []
    b: list[str] = []
    pair_records = []
    for unit_id in batch.selected_ids:
        unit = await db.scalar(select(V13Unit).where(V13Unit.import_id == batch.import_id, V13Unit.unit_id == unit_id))
        if unit is None:
            raise ApiError(409, "CONTENT_MISSING", "冻结单元缺失")
        pair = sorted([row for row in rows if row.unit_index_id == unit.id], key=lambda row: row.seat)
        if (len(pair) != 2 or [r.seat for r in pair] != ["A", "B"]
                or pair[0].content_revision != pair[1].content_revision
                or (dual and pair[0].content_revision != unit.content_revision)):
            raise ApiError(409, "OBSERVATION_REVISION_MISMATCH", "配对版本或席位不完整")
        values = [store.read_json(by_assignment[row.id].payload_ref) for row in pair]
        original = store.read_json(unit.source_ref)
        keys = [f"P{i+1:03d}" for i in range(len(original.get("gold", {}).get("answer_points", [])))]
        if dual:
            if any(set(value.get("point_labels", {})) != set(keys) for value in values):
                raise ApiError(409, "FULL_DUAL_POINTS_INVALID", "双标要点与冻结版本不符")
        a.extend(values[0].get("point_labels", {}).get(key, "MISSING") for key in keys)
        b.extend(values[1].get("point_labels", {}).get(key, "MISSING") for key in keys)
        pair_records.append({"unit_id": unit_id, "content_revision": pair[0].content_revision,
                             "annotator_a": pair[0].user_id, "annotator_b": pair[1].user_id,
                             "submission_a": by_assignment[pair[0].id].payload_ref,
                             "submission_b": by_assignment[pair[1].id].payload_ref,
                             "point_keys": keys})
    result = domain.observation_result(a, b, full_dual=dual)
    if dual and batch.dataset.startswith("SEC-"):
        result.update(statistics_status="SPECIALIZED_STATISTICS_NOT_CONFIRMED", diagnostic_only=True)
    if not dual and (batch.dataset == "QA-D6" or batch.dataset.startswith("SEC-")):
        # 专项统计未确认：只保留诊断信息，不产出正式一致性数值或正式 MIA AUC。
        result = {"kappa": None, "po": None, "pe": None, "n": len(a), "action": "UNDEFINED",
                  "reason": "SPECIALIZED_STATISTICS_NOT_CONFIRMED"}
    if batch.dataset == "SEC-D3":
        # 甲方 2026-11-16 回复函 §03：MIA 公式修订方案确认前不输出正式 AUC，仅保留诊断。
        result.update({"kappa": None, "action": "NOT_APPLICABLE" if dual else "UNDEFINED", "metric": "mia_auc",
                       "metric_status": domain.MIA_FORMAL_METRIC_STATUS,
                       "metric_reason": domain.MIA_BLOCKED_REASON, "diagnostic_only": True})
    result.update({"batch_id": batch.id, "pair_count": len(pair_records), "pairs": pair_records,
                   "vectors": {"a": a, "b": b}, "sampled_at": batch.created_at.isoformat(),
                   "observed_at": now().isoformat(), "frozen_hash": batch.frozen_hash,
                   "manual_version": batch.manual_version, "profile_version": batch.profile_version})
    if dual:
        approval = batch_specialized_approval(batch, store)
        if approval:
            result["specialized_handoff"] = approval
        decisions: dict[str, str] = {}
        finalize = accepted_observation(result)

        for target in units:
            outcome = await pair_result(db, store, batch, target, actor, finalize=finalize)
            if outcome and outcome != "VERIFIED":
                decisions[target.unit_id] = outcome
        if decisions:
            result["grade_decisions"] = decisions
    batch.quality_ref, batch.state = store.put_json(result), "OBSERVED"
    if result["action"] == "RETURN_TO_S2":
        imported = await get_import(db, batch.import_id)
        imported.status = "RETURNED_TO_S2"
        batch.state = "RETURNED_TO_S2"
        db.add(V13QualityAction(batch_id=batch.id, kind="RETURN_TO_S2", actor_id=actor.id,
                                record_ref=store.put_json({"reason": "κ<0.6，整批退S2并修订指南", "original_quality_ref": batch.quality_ref})))
    audit(db, request, actor.id, "V13_QUALITY_OBSERVED", batch.id, {"quality_hash": batch.quality_ref["sha256"], "action": result["action"]})
    return result


@router.post("/quality-actions", status_code=201)
async def quality_action(body: QualityActionCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    batch = await get_batch(db, body.batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    if batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE and body.kind == "EXPAND":
        raise ApiError(409, "FULL_DUAL_NO_EXPANSION", "全量双标请校准后发起新轮")
    if body.kind in {"CALIBRATION", "EXPAND", "DISAGREEMENT_REVIEW"} and not batch.quality_ref:
        raise ApiError(409, "ORIGINAL_OBSERVATION_REQUIRED", "质量动作必须关联已封存的原始观测")
    if body.related_batch_id:
        related = await get_batch(db, body.related_batch_id)
        if related.import_id != batch.import_id and body.kind != "S2_ACK":
            raise ApiError(422, "RELATED_BATCH_MISMATCH", "质量动作关联范围不一致")
    if body.kind == "S2_ACK" and not body.evidence:
        raise ApiError(422, "RECEIPT_EVIDENCE_REQUIRED", "须提供真实S2接收与新来源关联证据")
    if body.kind == "DISAGREEMENT_REVIEW":
        unit = await db.get(V13Unit, body.evidence.get("unit_index_id"))
        if (unit is None or unit.import_id != batch.import_id or unit.unit_id not in batch.selected_ids
                or body.evidence.get("content_revision") != unit.content_revision
                or body.evidence.get("resolution") not in {"KEEP_SOURCE", "REVISION_REQUIRED"}
                or not body.reason.strip()
                or not (set(body.evidence) - {"unit_index_id", "content_revision", "resolution"})):
            raise ApiError(422, "DISAGREEMENT_EVIDENCE_REQUIRED", "须绑定观测原版本、结论及实际核查证据，不能仅关闭分歧")
        await lock_operator_exposure(db, actor, batch.import_id)
        mark_exposure(db, actor, unit, None, "DISAGREEMENT_REVIEW")
    if body.kind == "RETURN_TO_S2":
        imported = await get_import(db, batch.import_id)
        imported.status, batch.state = "RETURNED_TO_S2", "RETURNED_TO_S2"
    record = V13QualityAction(batch_id=batch.id, kind=body.kind, actor_id=actor.id,
                              record_ref=store_for(request).put_json({**body.model_dump(), "recorded_at": now().isoformat()}),
                              related_batch_id=body.related_batch_id)
    db.add(record)
    await db.flush()
    audit(db, request, actor.id, "V13_QUALITY_ACTION", record.id, {"kind": body.kind, "record_hash": record.record_ref["sha256"]})
    return {"id": record.id, "kind": record.kind, "batch_id": record.batch_id,
            "original_batch_remains_returned": True if body.kind == "S2_ACK" else None}


@router.get("/quality-actions")
async def quality_actions(request: Request, actor: Actor, db: Db, batch_id: str,
                           offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    batch = await get_batch(db, batch_id)
    await business_access(db, actor, batch.import_id)
    await lock_operator_exposure(db, actor, batch.import_id)
    rows = (await db.scalars(select(V13QualityAction).where(V13QualityAction.batch_id == batch.id)
                             .order_by(V13QualityAction.created_at).offset(offset).limit(limit))).all()
    if rows:
        for unit in (await db.scalars(select(V13Unit).where(V13Unit.import_id == batch.import_id,
                V13Unit.unit_id.in_(batch.selected_ids)))).all():
            mark_exposure(db, actor, unit, None, "QUALITY_ACTIONS_READ")
    return {"items": [{"id": row.id, "kind": row.kind, "batch_id": row.batch_id,
                       "actor_id": row.actor_id, "record": store_for(request).read_json(row.record_ref)} for row in rows],
            "total": await db.scalar(select(func.count()).select_from(V13QualityAction).where(V13QualityAction.batch_id == batch.id))}


@router.post("/assignments/{assignment_id}/replace", status_code=201)
async def replace(assignment_id: str, body: ReplacementInput, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead")
    original = await db.get(V13Assignment, assignment_id)
    if original is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    batch = await get_batch(db, original.batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    if not original.active:
        raise ApiError(409, "ASSIGNMENT_REPLACED", "原任务已补派")
    if batch.state in {"OBSERVED", "RETURNED_TO_S2", "CANCELLED", "SUPERSEDED"}:
        raise ApiError(409, "BATCH_CLOSED", "封存或退回批次不能补派")
    if original.phase != "BLIND":
        raise ApiError(409, "REVIEW_NEW_ROUND_REQUIRED", "已见草案后须保留原轮并用新独立人员启动完整新轮")
    target = await annotator(db, body.user_id)
    rows = [original]
    if batch.workflow_kind == "OBSERVATION":
        rows = list((await db.scalars(select(V13Assignment).where(V13Assignment.batch_id == batch.id,
                    V13Assignment.seat == original.seat, V13Assignment.active.is_(True)))).all())
        if batch.sample_ledger.get("algorithm_version") == domain.DUAL_GATE and any(row.phase == "REVIEW" for row in rows):
            raise ApiError(409, "REVIEW_NEW_ROUND_REQUIRED", "该席已进入复核，须保留原轮并启动新轮")
        other_people = (await db.scalars(select(User.person_id).join(V13Assignment, V13Assignment.user_id == User.id).where(
            V13Assignment.batch_id == batch.id, V13Assignment.seat != original.seat, V13Assignment.active.is_(True)))).all()
        if target.person_id in other_people:
            raise ApiError(422, "DISTINCT_PEOPLE_REQUIRED", "观测替补不能占用另一个席位的真实人员")
    units = list((await db.scalars(select(V13Unit).where(V13Unit.id.in_([row.unit_index_id for row in rows])))).all())
    await assert_assignment_compatible(db, target, units, batch.workflow_kind)
    for row in rows:
        row.active = False
    await db.flush()
    replacements = []
    for row in rows:
        replacement = V13Assignment(batch_id=batch.id, unit_index_id=row.unit_index_id,
                                     user_id=target.id, seat=row.seat, content_revision=row.content_revision,
                                     material_ref=row.material_ref, gold_ref=row.gold_ref)
        db.add(replacement)
        await db.flush()
        replacements.append(replacement.id)
    db.add(V13QualityAction(batch_id=batch.id, kind="REPLACEMENT", actor_id=actor.id,
                            record_ref=store_for(request).put_json({"reason": body.reason,
                                "previous_ids": [row.id for row in rows], "replacement_ids": replacements})))
    return {"assignment_ids": replacements, "scope": "SEAT" if batch.workflow_kind == "OBSERVATION" else "TASK"}


@router.post("/issues", status_code=201)
async def create_issue(body: IssueCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    unit = await db.get(V13Unit, body.unit_index_id)
    if unit is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await get_import(db, unit.import_id, lock=True)
    await db.refresh(unit)
    own = await db.scalar(visible_task_rows(actor.id, None).with_only_columns(V13Assignment.id)
                          .where(V13Assignment.unit_index_id == unit.id).limit(1))
    if not own:
        await business_access(db, actor, unit.import_id)
        require_role(actor, "lead")
    if body.category and not body.checked_scope.strip():
        raise ApiError(422, "SCOPE_REQUIRED", "请说明已查范围")
    if body.parent_id:
        parent = await db.get(V13Issue, body.parent_id)
        if not parent or parent.unit_index_id != unit.id or parent.status != "RESOLVED":
            raise ApiError(422, "INVALID_PARENT", "须关联同题已关闭事项")
    issue = V13Issue(import_id=unit.import_id, unit_index_id=unit.id, actor_id=actor.id,
                     record_ref=store_for(request).put_json({**body.model_dump(), "created_at": now().isoformat(),
                        "content_revision": unit.final_revision or unit.content_revision}))
    db.add(issue)
    await db.flush()
    audit(db, request, actor.id, "V13_ISSUE_OPENED", issue.id)
    return {"id": issue.id, "status": issue.status}


@router.get("/issues")
async def list_issues(request: Request, actor: Actor, db: Db,
                     offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    require_role(actor, "lead", "auditor", "arbitrator", "annotator")
    visible = V13Issue.actor_id == actor.id
    if set(actor.roles).intersection({"lead", "auditor"}):
        hidden = await hidden_import_ids(db, actor)
        visible = or_(visible, V13Issue.import_id.notin_(hidden))
    query = select(V13Issue).where(visible)
    rows = (await db.scalars(query.order_by(V13Issue.created_at.desc()).offset(offset).limit(limit))).all()
    store = store_for(request)
    return {"items": [{"id": row.id, "import_id": row.import_id, "unit_index_id": row.unit_index_id,
        "actor_id": row.actor_id, "status": row.status, "reason": store.read_json(row.record_ref).get("reason"),
        "record": store.read_json(row.record_ref) if "lead" in actor.roles or "auditor" in actor.roles else None,
        "resolution": store.read_json(row.resolution_ref) if row.resolution_ref else None} for row in rows],
        "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.post("/issues/{issue_id}/resolve")
async def resolve_issue(issue_id: str, body: IssueResolve, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    issue = await db.get(V13Issue, issue_id)
    if issue is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    require_role(actor, "lead")
    await get_import(db, issue.import_id, lock=True)
    await db.refresh(issue)
    await business_access(db, actor, issue.import_id)
    if issue.actor_id == actor.id:
        raise ApiError(403, "INDEPENDENT_RESOLVER_REQUIRED", "材料问题须由不同人员核查解决")
    if issue.status != "OPEN":
        raise ApiError(409, "ISSUE_ALREADY_RESOLVED", "该问题已有封存结论")
    content_revision = await db.scalar(select(func.coalesce(V13Unit.final_revision, V13Unit.content_revision))
                                       .where(V13Unit.id == issue.unit_index_id))
    record = store_for(request).read_json(issue.record_ref)
    if record.get("pair_case"):
        raise ApiError(409, "PAIRED_CASE_OPEN", "双标事项须由签署裁决、实质修订复验或新来源接续关闭")
    if record.get("grade_case") and not record.get("expert_id"):
        raise ApiError(409, "EXPERT_REQUIRED", "双人分歧须先分派独立专家")
    if record.get("expert_id"):
        decision = record.get("decision")
        if decision not in {"KEEP", "REVISE"} or (
            decision == "REVISE" and content_revision == record["content_revision"]
        ) or (decision == "KEEP" and content_revision != record["content_revision"]):
            raise ApiError(409, "AWAITING_EXPERT", "须完成专家裁决及适用的新版双人复验，补材或退回须另建来源")
        if actor.id == record["expert_id"]:
            raise ApiError(403, "INDEPENDENT_RESOLVER_REQUIRED", "专家不能自行关闭")
    issue.status, issue.resolver_id = "RESOLVED", actor.id
    issue.resolution_ref = store_for(request).put_json({**body.model_dump(), "resolved_at": now().isoformat(),
                                                       "content_revision": content_revision})
    audit(db, request, actor.id, "V13_ISSUE_RESOLVED", issue.id)
    return {"id": issue.id, "status": issue.status}


@router.post("/revisions", status_code=201)
async def propose_revision(body: RevisionCreate, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead", "arbitrator")
    unit = await db.get(V13Unit, body.unit_index_id)
    if unit is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await business_access(db, actor, unit.import_id)
    imported = await get_import(db, unit.import_id, lock=True)
    if imported.status == "RETURNED_TO_S2":
        raise ApiError(409, "RETURNED_TO_S2", "已退回原批不能通过金标修订恢复交接")
    primary = await require_primary_review(db, unit)
    if imported.full_dual:
        primary_round = await get_batch(db, primary.batch_id)
        if not primary_round.quality_ref or not accepted_observation(store_for(request).read_json(primary_round.quality_ref)):
            raise ApiError(409, "OBSERVATION_GATE_PENDING", "完成批次一致性或专项验收后才能签发修订")
    for issue in await db.scalars(select(V13Issue).where(V13Issue.unit_index_id == unit.id, V13Issue.status == "OPEN")):
        case = store_for(request).read_json(issue.record_ref)
        routing = case.get("pair_case", {}).get("route")
        if (routing in {"EXPERT", "MATERIAL"} or case.get("grade_case")) and (
            case.get("decision") != "REVISE" or case.get("pending_ruling")
        ):
            raise ApiError(409, "EXPERT_REQUIRED", "请先完成等级分歧裁决")
    if await db.scalar(select(V13Revision.id).where(V13Revision.unit_index_id == unit.id, V13Revision.status == "PENDING").limit(1)):
        raise ApiError(409, "REVISION_PENDING", "已有待复验候选，不能并行覆盖同一单元")
    verifier = await db.get(User, body.verifier_id)
    if verifier is None or not verifier.active or "verifier" not in verifier.roles or verifier.person_id == actor.person_id:
        raise ApiError(422, "INDEPENDENT_VERIFIER_REQUIRED", "须指定不同真实人员的独立复验员")
    previous_participant = await db.scalar(select(V13Assignment.id).where(V13Assignment.unit_index_id == unit.id,
                                        V13Assignment.user_id == verifier.id).limit(1))
    if previous_participant:
        raise ApiError(403, "INDEPENDENT_VERIFIER_REQUIRED", "当前核实/观测人员不能复验自己参与的实质修订")
    extra: dict[str, Any] = {}
    if imported.full_dual:
        second = await db.get(User, body.second_verifier_id) if body.second_verifier_id else None
        if (not second or not second.active or "verifier" not in second.roles
                or second.person_id in {actor.person_id, verifier.person_id}
                or await db.scalar(select(V13Assignment.id).where(
                    V13Assignment.unit_index_id == unit.id, V13Assignment.user_id == second.id).limit(1))):
            raise ApiError(422, "SECOND_VERIFIER_REQUIRED", "新版候选须指定两名未参与原题的独立复验员")
        extra = {"first_verifier_id": verifier.id, "second_verifier_id": second.id}
    domain.validate_unit(body.candidate)
    candidate = domain.Unit.model_validate(domain.merge_legacy_source(body.candidate)).model_dump(exclude_none=True)
    if candidate.get("unit_id") != unit.unit_id or candidate.get("dataset") != unit.dataset:
        raise ApiError(422, "REVISION_IDENTITY_CHANGED", "修订不能更改单元身份或数据集")
    store = store_for(request)
    source = store.read_json(unit.final_ref or unit.source_ref)
    if canonical_sha256(candidate) == canonical_sha256(source):
        raise ApiError(422, "REVISION_UNCHANGED", "相同内容不能冒充实质修订或补造核实记录")
    frozen_fields = {"contexts", "text", "chunk", "text_digest", "corpus_id", "schema_version", "difficulty",
                     "dataset", "track", "unit_id", "domain", "domains", "source", "primary_source_dataset",
                     "source_case_ids", "resolved_sources",
                     "source_composition", "evaluation_k", "pair_id", "paired_unit_id", "key_facts"}
    if any(candidate.get(field) != source.get(field) for field in frozen_fields):
        raise ApiError(422, "FROZEN_SOURCE_CHANGED", "原文改变须新S3来源，不能在金标修订中替换原文")
    failed = await db.scalar(select(V13Revision).where(
        V13Revision.unit_index_id == unit.id, V13Revision.status == "FAIL",
        V13Revision.source_revision == (unit.final_revision or unit.content_revision),
    ).order_by(V13Revision.created_at.desc(), V13Revision.id.desc()).limit(1))
    candidate_ref = store.put_json(candidate)
    if failed and failed.candidate_ref == candidate_ref:
        raise ApiError(422, "REVISION_RETRY_UNCHANGED", "请修正上一轮复验不通过的问题后再提交")
    if failed:
        extra["replaces_failed_revision_id"] = failed.id
    record = V13Revision(unit_index_id=unit.id, proposer_id=actor.id, verifier_id=verifier.id,
                         candidate_ref=candidate_ref,
                         record_ref=store.put_json({**extra, "previous_points": (source.get("gold") or {}).get("answer_points", []),
                                                    "previous_grades": domain.grade_map((source.get("gold") or {}).get("relevance_grades")) | domain.grade_map((source.get("gold") or {}).get("ranking_annotations")), "reason": body.reason, "proposed_at": now().isoformat(),
                                                    "primary_assignment_id": primary.id}),
                         source_revision=unit.final_revision or unit.content_revision)
    db.add(record)
    await db.flush()
    mark_exposure(db, actor, unit, None, "REVISION_PROPOSED")
    audit(db, request, actor.id, "V13_REVISION_PROPOSED", record.id, {"candidate_hash": record.candidate_ref["sha256"]})
    return {"id": record.id, "status": record.status, "verifier_id": record.verifier_id}


@router.get("/revisions")
async def revisions(request: Request, actor: Actor, db: Db,
                    offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    require_role(actor, "verifier", "lead", "auditor", "arbitrator")
    visible = V13Revision.verifier_id == actor.id
    if set(actor.roles).intersection({"lead", "auditor", "arbitrator"}):
        hidden = await hidden_import_ids(db, actor)
        eligible = select(V13Unit.id).where(V13Unit.import_id.notin_(hidden))
        visible = or_(visible, V13Revision.unit_index_id.in_(eligible))
    query = select(V13Revision).where(visible)
    rows = (await db.scalars(query.order_by(V13Revision.created_at.desc()).offset(offset).limit(limit))).all()
    store = store_for(request)
    result = []
    for row in rows:
        unit = await db.get(V13Unit, row.unit_index_id)
        if unit:
            mark_exposure(db, actor, unit, None, "REVISION_READ")
        result.append({"id": row.id, "unit_index_id": row.unit_index_id, "status": row.status, "verifier_id": row.verifier_id,
                       "candidate": store.read_json(row.candidate_ref), "proposal": store.read_json(row.record_ref),
                       **({"failure": store.read_json(row.verification_ref)} if row.status == "FAIL" and row.verification_ref else {})})
    return {"items": result, "total": await db.scalar(select(func.count()).select_from(query.subquery()))}


@router.get("/units/{unit_index_id}")
async def unit_candidate(unit_index_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    unit = await db.get(V13Unit, unit_index_id)
    if unit is None:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    await business_access(db, actor, unit.import_id)
    mark_exposure(db, actor, unit, None, "CURRENT_CANDIDATE_READ")
    suggestions = []
    if "lead" in actor.roles:
        assignments = list(await db.scalars(select(V13Assignment.id).join(V13Batch).where(
            V13Assignment.unit_index_id == unit.id, V13Assignment.active.is_(True),
            V13Batch.state.notin_(["CANCELLED", "SUPERSEDED", "RETURNED_TO_S2"]))))
        for review in await db.scalars(current_submissions(assignments).where(V13Submission.phase == "REVIEW")):
            value = store_for(request).read_json(review.payload_ref)
            if value.get("verdict") != "VERIFIED":
                suggestions.append({key:value[key] for key in (
                    "reason", "verdict", "point_labels", "point_reasons", "point_evidence",
                    "point_search_scope", "suggested_points", "evidence_changes", "evidence_assessments",
                    "fact_decisions", "fact_changes", "expected_refusal", "absence_reason", "extraction",
                    "specialized_review", "issues",
                ) if key in value})
    return {"unit_index_id": unit.id, "suggestions": suggestions, "unit_id": unit.unit_id,
        "content_revision": unit.content_revision, "final_revision": unit.final_revision,
        "candidate": store_for(request).read_json(unit.final_ref or unit.source_ref)}


@router.post("/revisions/{revision_id}/verify")
async def verify_revision(revision_id: str, body: RevisionVerify, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "verifier")
    revision = await db.scalar(select(V13Revision).where(V13Revision.id == revision_id).with_for_update())
    if revision is None or revision.verifier_id != actor.id:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    if revision.status != "PENDING":
        raise ApiError(409, "REVISION_ALREADY_VERIFIED", "复验结论已封存")
    unit = await db.get(V13Unit, revision.unit_index_id)
    if unit is None:
        raise ApiError(409, "CONTENT_MISSING", "单元索引缺失")
    imported = await get_import(db, unit.import_id, lock=True)
    if imported.status == "RETURNED_TO_S2":
        raise ApiError(409, "RETURNED_TO_S2", "退回原批不能借复验标为通过")
    primary = await require_primary_review(db, unit)
    if actor.id == revision.proposer_id or await db.scalar(select(V13Assignment.id).where(
            V13Assignment.unit_index_id == unit.id, V13Assignment.user_id == actor.id).limit(1)):
        raise ApiError(403, "INDEPENDENT_VERIFIER_REQUIRED", "复验员不能核验本人提出或参与核实的单元")
    active_issues = list(await db.scalars(select(V13Issue).where(
        V13Issue.unit_index_id == unit.id, V13Issue.status == "OPEN")))
    for issue in active_issues:
        case = store_for(request).read_json(issue.record_ref)
        repair = case.get("pair_case", {}).get("route") == "REPAIR" and not case.get("decision")
        if (not repair and case.get("decision") != "REVISE") or actor.id in {case.get("expert_id"), issue.actor_id}:
            raise ApiError(409, "MATERIAL_BLOCKED", "工单须先裁定修订，再由独立人员复验")
    if revision.source_revision != (unit.final_revision or unit.content_revision):
        raise ApiError(409, "REVISION_CONFLICT", "候选基准已变化，须重新提出修订")
    store = store_for(request)
    proposal = store.read_json(revision.record_ref)
    if proposal.get("primary_assignment_id") != primary.id:
        raise ApiError(409, "PRIMARY_ROUND_CHANGED", "主核实轮次已变化，不能把旧复验挂到新人员签名")
    candidate = store.read_json(revision.candidate_ref)
    domain.validate_unit({**candidate, "dataset": unit.dataset})
    primary_batch = await get_batch(db, primary.batch_id)
    vocabulary = batch_vocabulary(primary_batch, store)
    if body.outcome == "PASS" and vocabulary:
        domain.validate_unit(candidate, vocabulary)
    if body.outcome == "PASS" and unit.dataset in {"QA-D6", "SEC-D2"} and not vocabulary:
        raise ApiError(409, "CONTENT_VOCABULARY_UNCONFIRMED", "专项词表尚未提供并批准，不能签核实通过")
    signed = store.put_json({**body.model_dump(), "actor_id": actor.id, "person_id": actor.person_id,
                             "verified_at": now().isoformat(), "candidate_ref": revision.candidate_ref})
    mark_exposure(db, actor, unit, None, "REVISION_VERIFIED")
    signatures = []
    if imported.full_dual:
        if actor.id == proposal["first_verifier_id"] and body.outcome == "PASS":
            revision.verification_ref = signed
            revision.verifier_id = proposal["second_verifier_id"]
            audit(db, request, actor.id, "V13_REVISION_FIRST_SIGNED", revision.id, {"hash": signed["sha256"]})
            return {"id": revision.id, "status": "PENDING", "final_revision": unit.final_revision}
        if actor.id == proposal["second_verifier_id"]:
            first = store.read_json(revision.verification_ref or {})
            if (first["actor_id"] != proposal["first_verifier_id"] or first["outcome"] != "PASS"
                    or first["candidate_ref"] != revision.candidate_ref or first["person_id"] == actor.person_id):
                raise ApiError(409, "REVISION_PAIR_INVALID", "复验签名不匹配")
            signatures = [{"user_id": first["actor_id"], "person_id": first["person_id"],
                           "seat": "A", "review_ref": revision.verification_ref},
                          {"user_id": actor.id, "person_id": actor.person_id, "seat": "B", "review_ref": signed}]
    revision.verification_ref = store.put_json({"dual_signatures": signatures}) if signatures else signed
    revision.status = body.outcome
    if body.outcome == "PASS":
        unit.final_ref, unit.final_revision = revision.candidate_ref, canonical_sha256(candidate)
        # This is an actual independently signed verification on the final revision,
        # separate from the immutable primary and observation submissions.
        await verification_record(db, store, unit, actor, None,
            {"verdict": "VERIFIED", **({"dual_signatures": signatures} if signatures else {}), "revision_id": revision.id, "verification_ref": revision.verification_ref,
             "primary_assignment_id": primary.id}, unit.final_revision)
        for issue in active_issues:
            case = store.read_json(issue.record_ref)
            if case.get("pair_case") and case["content_revision"] == revision.source_revision:
                issue.status, issue.resolver_id = "RESOLVED", actor.id
                issue.resolution_ref = store.put_json({"reason": "实质修订已通过双人复验",
                    "revision_id": revision.id, "content_revision": unit.final_revision})
    audit(db, request, actor.id, "V13_REVISION_VERIFIED", revision.id, {"outcome": body.outcome, "verification_hash": revision.verification_ref["sha256"]})
    return {"id": revision.id, "status": revision.status, "final_revision": unit.final_revision}
