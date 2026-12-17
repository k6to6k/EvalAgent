"""Expert cases and optional, non-contract quality records."""

import secrets
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import Field, StrictBool, StrictInt
from sqlalchemy import select

from ..db import lock_scope
from ..domain.pilot import Attachment, Comparison, evaluate, ratio
from ..models import User, now
from ..models_v13 import V13Assignment, V13Batch, V13Issue, V13Revision, V13Unit
from ..schemas_v13 import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.gold_decisions import apply_grades, grades
from ..services.workflow_v13 import (
    accepted_observation,
    assert_assignment_compatible,
    business_access,
    current_submissions,
    current_verification_records,
    get_import,
    mark_exposure,
    split_unit,
    store_for,
)

router = APIRouter()


class CaseAction(StrictModel):
    final_grades: dict[str, StrictInt] | None = None
    action: Literal["ASSIGN", "INITIAL", "KEEP", "REVISE", "MATERIAL", "RETURN", "DEFER"]
    expert_id: str | None = None
    reason: str = Field(min_length=1, max_length=4000)
    citation: str = Field(default="", max_length=2000)


@router.get("/expert-inbox")
async def inbox(request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "arbitrator")
    store = store_for(request)
    items = []
    for row in await db.scalars(
        select(V13Issue).where(V13Issue.status == "OPEN").order_by(V13Issue.created_at)
    ):
        record = store.read_json(row.record_ref)
        if record.get("expert_id") != actor.id or record.get("decision") in {
            "KEEP",
            "REVISE",
            "RETURN",
        }:
            continue
        if paired := record.get("pair_case"):
            round_owner = await db.get(V13Batch, paired["batch_id"])
            if not round_owner or round_owner.state not in {"REVIEW_OPEN", "OBSERVED"}:
                continue
        unit = await db.get(V13Unit, row.unit_index_id)
        if not unit:
            continue
        await business_access(db, actor, unit.import_id)
        if record["content_revision"] != (unit.final_revision or unit.content_revision):
            continue
        source = store.read_json(unit.final_ref or unit.source_ref)
        item: dict[str, Any] = {
            "id": row.id,
            "material": split_unit(source)[0],
            "assigned_at": record["assigned_at"],
        }
        if record.get("initial"):
            if record.get("grade_case", {}).get("grade_only"):
                item["grade_choices"] = {"original": grades(source), "proposals":record["grade_case"]["proposals"]}
            ids = list(
                await db.scalars(
                    select(V13Assignment.id).where(
                        V13Assignment.unit_index_id == unit.id, V13Assignment.active.is_(True)
                    )
                )
            )
            reviews = [
                store.read_json(s.payload_ref)
                for s in await db.scalars(current_submissions(ids))
                if s.phase == "REVIEW"
            ]
            item.update(
                initial=record["initial"],
                question=record["reason"],
                gold=source.get("gold"),
                reviews=[
                    {
                        k: r[k]
                        for k in (
                            "point_labels",
                            "point_evidence",
                            "verdict",
                            "point_reasons",
                            "evidence_assessments",
                            "suggested_points",
                            "evidence_changes",
                            "fact_decisions",
                            "fact_changes",
                            "specialized_review",
                            "expected_refusal",
                            "absence_reason",
                            "extraction",
                            "issues",
                            "reason",
                        )
                        if k in r
                    }
                    for r in reviews
                ],
            )
        items.append(item)
    for unit_row in await db.scalars(select(V13Unit).where(V13Unit.pilot_ref.is_not(None))):
        assert unit_row.pilot_ref
        history = store.read_json(unit_row.pilot_ref)
        extra = history.get("supplement") or {}
        if (
            extra.get("expert") == actor.id
            and not extra.get("result")
            and extra["revision"] == (unit_row.final_revision or unit_row.content_revision)
        ):
            await business_access(db, actor, unit_row.import_id)
            material = split_unit(store.read_json(unit_row.final_ref or unit_row.source_ref))[0]
            items.append(
                {
                    "id": unit_row.id,
                    "assigned_at": extra["at"],
                    "supplement": True,
                    "question": material["question"],
                    "documents": [
                        {
                            "key": str(i),
                            "text": next(
                                d["text"] for d in material["contexts"] if d["doc_id"] == doc
                            ),
                        }
                        for i, doc in enumerate(extra["docs"])
                    ],
                }
            )
        check = history.get("audit") or {}
        if (
            check.get("expert") != actor.id
            or check.get("result")
            or check["revision"] != (unit_row.final_revision or unit_row.content_revision)
        ):
            continue
        await business_access(db, actor, unit_row.import_id)
        original = store.read_json(unit_row.source_ref)
        final = store.read_json(unit_row.final_ref or unit_row.source_ref)
        pair = [original.get("gold"), final.get("gold")]
        items.append(
            {
                "id": unit_row.id,
                "material": split_unit(original)[0],
                "audit": True,
                "assigned_at": check["at"],
                "versions": pair[::-1] if check["reverse"] else pair,
            }
        )
    return {"items": items, "total": len(items)}


@router.post("/issues/{issue_id}/expert")
async def expert_action(
    issue_id: str, body: CaseAction, request: Request, actor: Actor, db: Db
) -> dict[str, str]:
    issue = await db.get(V13Issue, issue_id)
    if not issue:
        raise ApiError(404, "NOT_FOUND", "工单不存在")
    await get_import(db, issue.import_id, lock=True)
    await db.refresh(issue)
    await business_access(db, actor, issue.import_id)
    unit = await db.get(V13Unit, issue.unit_index_id)
    assert unit
    store = store_for(request)
    case = store.read_json(issue.record_ref)
    paired = case.get("pair_case")
    round_owner = await db.get(V13Batch, paired["batch_id"]) if paired else None
    if paired and (not round_owner or round_owner.state not in {"REVIEW_OPEN", "OBSERVED"}):
        raise ApiError(409, "CASE_FROZEN", "双标轮次已终止")
    if (
        issue.status != "OPEN"
        or case.get("decision") in {"KEEP", "REVISE", "RETURN"}
        or case["content_revision"] != (unit.final_revision or unit.content_revision)
    ):
        raise ApiError(409, "CASE_FROZEN", "工单已裁决或题目版本已变化")
    if not body.reason.strip():
        raise ApiError(422, "REASON_REQUIRED", "需填写理由")
    stamp = now().isoformat()
    if body.action == "ASSIGN":
        require_role(actor, "lead")
        expert = await db.get(User, body.expert_id) if body.expert_id else None
        author = await db.get(User, issue.actor_id)
        if (
            not expert
            or not expert.active
            or "arbitrator" not in expert.roles
            or not author
            or expert.person_id in {actor.person_id, author.person_id}
        ):
            raise ApiError(422, "INDEPENDENT_EXPERT", "须指定独立专家")
        await lock_scope(db, "v13-person:" + expert.person_id)
        await assert_assignment_compatible(db, expert, [unit], "EXPERT")
        await business_access(db, expert, unit.import_id)
        case.update(expert_id=expert.id, assigned_at=stamp, initial=None, decision=None)
    else:
        require_role(actor, "arbitrator")
        if actor.id != case.get("expert_id"):
            raise ApiError(403, "NOT_ASSIGNED", "仅当前接手专家可以操作")
        if not case.get("initial"):
            if body.action != "INITIAL":
                raise ApiError(409, "INITIAL_REQUIRED", "须先独立判断")
            await lock_scope(db, "v13-person:" + actor.person_id)
            await assert_assignment_compatible(db, actor, [unit], "EXPERT")
            mark_exposure(db, actor, unit, None, "EXPERT_REVIEW")
            case["initial"] = body.reason
        else:
            if body.action == "INITIAL" or not body.citation.strip():
                raise ApiError(422, "CITATION_REQUIRED", "首次判断已封存，裁决需写明引用或缺失范围")
            context = case.get("pair_case") or case.get("grade_case")
            if context and body.action in {"KEEP", "REVISE"}:
                if actor.person_id in {s["person_id"] for s in context["signatures"]}:
                    raise ApiError(403, "INDEPENDENT_EXPERT", "不得裁决自己参与的双标")
                if context["grade_only"] or (paired and body.action == "KEEP"):
                    old = grades(store.read_json(unit.source_ref))
                    final = old if body.action == "KEEP" else (body.final_grades or {})
                    if body.action == "REVISE" and (not final or final == old):
                        raise ApiError(422,"GRADE_REQUIRED","请选择最终等级，等级不变请维持原稿")
                    resolution = {**body.model_dump(), "expert_id":actor.id, "at":stamp, "final_grades":final}
                    if round_owner and round_owner.state == "REVIEW_OPEN":
                        if body.action == "REVISE":
                            from ..services.gold_decisions import update_gold
                            update_gold(store.read_json(unit.source_ref), final)
                        case["pending_ruling"] = resolution
                    else:
                        if round_owner and not accepted_observation(store.read_json(round_owner.quality_ref or {})):
                            case["pending_ruling"] = resolution
                        else:
                            await apply_grades(db,store,unit,actor,context,final,resolution)
                            issue.status,issue.resolver_id="RESOLVED",actor.id
                            issue.resolution_ref=store.put_json({**resolution,"content_revision":unit.final_revision or unit.content_revision})
            case["decision"] = body.action
    case.setdefault("events", []).append({**body.model_dump(), "actor": actor.id, "at": stamp})
    issue.record_ref = store.put_json(case)
    audit(db, request, actor.id, "V13_EXPERT_" + body.action, issue.id)
    return {"id": issue.id, "action": body.action}


async def pilot_unit(db: Db, actor: Actor, uid: str) -> V13Unit:
    require_role(actor, "lead", "auditor")
    unit = await db.get(V13Unit, uid)
    if not unit:
        raise ApiError(404, "NOT_FOUND", "题目不存在")
    await get_import(db, unit.import_id, lock=True)
    await db.refresh(unit)
    await lock_scope(db, "v13-person:" + actor.person_id)
    await business_access(db, actor, unit.import_id)
    mark_exposure(db, actor, unit, None, "PILOT_READ")
    return unit


@router.get("/units/{uid}/pilot")
async def pilot_history(uid: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    unit = await pilot_unit(db, actor, uid)
    store = store_for(request)
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    return {
        "revision": unit.final_revision or unit.content_revision,
        "versions": history.get("versions", []),
        "audit": history.get("audit"),
        "supplement": history.get("supplement"),
    }


@router.post("/units/{uid}/pilot")
async def pilot_save(
    uid: str, body: Attachment, request: Request, actor: Actor, db: Db
) -> dict[str, int]:
    require_role(actor, "lead")
    unit = await pilot_unit(db, actor, uid)
    store = store_for(request)
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    versions = history.setdefault("versions", [])
    if body.revision != (unit.final_revision or unit.content_revision) or body.version != len(
        versions
    ):
        raise ApiError(409, "STALE_VERSION", "试验记录或题目版本已变化，请刷新后合并")
    if body.edit != "NONE" and not unit.final_revision:
        raise ApiError(422, "NO_REVISION", "没有已生效的修订")
    try:
        body.check(store.read_json(unit.final_ref or unit.source_ref))
    except ValueError as exc:
        raise ApiError(422, "INVALID_ATTACHMENT", str(exc)) from exc
    extra = history.get("supplement") or {}
    if extra and not extra.get("result") and extra["revision"] == body.revision:
        raise ApiError(409, "SUPPLEMENT_PENDING", "待匿名补判完成后再提交")
    versions.append({"body": body.model_dump(), "by": actor.id, "at": now().isoformat()})
    unit.pilot_ref = store.put_json(history)
    audit(db, request, actor.id, "V13_PILOT_SAVED", uid, {"version": len(versions)})
    return {"version": len(versions)}


@router.post("/units/{uid}/compare")
async def compare(
    uid: str, body: Comparison, request: Request, actor: Actor, db: Db
) -> dict[str, Any]:
    unit = await pilot_unit(db, actor, uid)
    store = store_for(request)
    versions = store.read_json(unit.pilot_ref).get("versions", []) if unit.pilot_ref else []
    if not versions:
        raise ApiError(409, "PILOT_REQUIRED", "请先保存试验记录")
    try:
        return {
            "unit_id": unit.unit_id,
            "k": body.k,
            "versions": [
                {
                    "version": i,
                    "revision": v["body"]["revision"],
                    "reason": v["body"]["reason"],
                    "systems": {
                        name: evaluate(Attachment.model_validate(v["body"]), run, body.k)
                        for name, run in body.systems.items()
                    },
                }
                for i, v in enumerate(versions, 1)
            ],
        }
    except ValueError as exc:
        raise ApiError(422, "INVALID_RUN", str(exc)) from exc


@router.get("/imports/{import_id}/feedback")
async def feedback(import_id: str, request: Request, actor: Actor, db: Db) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    imported = await get_import(db, import_id, lock=True)
    await lock_scope(db, "v13-person:" + actor.person_id)
    await business_access(db, actor, import_id)
    store = store_for(request)
    units = list(await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id)))
    verified = await current_verification_records(db, store, units)
    blocked = set(
        await db.scalars(
            select(V13Issue.unit_index_id).where(
                V13Issue.import_id == import_id, V13Issue.status == "OPEN"
            )
        )
    )
    repairs: dict[str, int] = {}
    for revision_id in await db.scalars(
        select(V13Revision.unit_index_id)
        .join(V13Unit, V13Unit.id == V13Revision.unit_index_id)
        .where(V13Unit.import_id == import_id)
    ):
        repairs[revision_id] = repairs.get(revision_id, 0) + 1
    manuals = {
        b.dataset: b.manual_version
        for b in await db.scalars(
            select(V13Batch)
            .where(
                V13Batch.import_id == import_id, V13Batch.state.notin_(["SUPERSEDED", "CANCELLED"])
            )
            .order_by(V13Batch.round)
        )
    }
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for unit in units:
        mark_exposure(db, actor, unit, None, "FEEDBACK_READ")
        source = store.read_json(unit.source_ref)
        model = str((source.get("metadata") or {}).get("generation_model") or "未知")
        key = (unit.dataset, unit.difficulty, model, manuals.get(unit.dataset, "未知"))
        history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
        revision = unit.final_revision or unit.content_revision
        row = history["versions"][-1]["body"] if history.get("versions") else {}
        if row.get("revision") != revision:
            row = {}
        check = history.get("audit") or {}
        groups.setdefault(key, []).append(
            {
                "unit_id": unit.unit_id,
                "revision": revision,
                "verified": unit.id in verified and unit.id not in blocked,
                "revised": bool(unit.final_revision),
                "revision_count": repairs.get(unit.id, 0),
                "recorded": bool(row),
                "edit": row.get("edit"),
                "minutes": row.get("minutes"),
                "defects": row.get("defects", []),
                "audit": {"mode": check["mode"], "result": check["result"]}
                if check.get("revision") == revision and check.get("result")
                else {},
            }
        )
    results = []
    for key, rows in groups.items():
        passed = [r for r in rows if r["verified"]]
        defects = [d for r in rows for d in r["defects"]]
        sampled = [r["audit"] for r in rows if r["audit"].get("mode") == "RANDOM"]
        reviewed = [r["audit"] for r in rows if r["revised"] and r["audit"]]
        results.append(
            {
                "dataset": key[0],
                "difficulty": key[1],
                "model": key[2],
                "manual": key[3],
                "units": rows,
                "coverage": ratio(sum(r["recorded"] for r in rows), len(rows)),
                "defect_rate": ratio(
                    sum(bool(r["defects"]) for r in rows), sum(r["recorded"] for r in rows)
                ),
                "revision_count": sum(r["revision_count"] for r in rows),
                "affected_units": sum(bool(r["defects"]) for r in rows),
                "defects": len(defects),
                "by_kind": {
                    k: sum(d["kind"] == k for d in defects) for k in {d["kind"] for d in defects}
                },
                "substantive": ratio(sum(r["edit"] == "SUBSTANTIVE" for r in passed), len(passed)),
                "polish": sum(r["edit"] == "POLISH" for r in passed),
                "residual": ratio(sum(c["result"]["error"] for c in sampled), len(sampled)),
                "regression": ratio(
                    sum(c["result"]["introduced"] for c in reviewed), len(reviewed)
                ),
                "minutes_per_defect": ratio(sum(r["minutes"] for r in rows), len(defects))
                if all(r["minutes"] is not None for r in rows)
                else None,
            }
        )
    return {
        "batch": imported.batch_id,
        "status": imported.status,
        "source_revision": imported.source_revision,
        "groups": results,
    }


class Sample(StrictModel):
    expert_id: str
    target: str | None = None


class Finding(StrictModel):
    better: Literal["A", "B", "SAME", "INSUFFICIENT"]
    reason: str = Field(min_length=1)
    error_a: StrictBool
    error_b: StrictBool


@router.post("/imports/{import_id}/audit-sample")
async def sample(
    import_id: str, body: Sample, request: Request, actor: Actor, db: Db
) -> dict[str, str]:
    require_role(actor, "lead")
    await get_import(db, import_id, lock=True)
    await business_access(db, actor, import_id)
    expert = await db.get(User, body.expert_id)
    if (
        not expert
        or not expert.active
        or "arbitrator" not in expert.roles
        or actor.person_id == expert.person_id
    ):
        raise ApiError(422, "INDEPENDENT_EXPERT", "须指定独立专家")
    await lock_scope(db, "v13-person:" + expert.person_id)
    await business_access(db, expert, import_id)
    store = store_for(request)
    units = list(await db.scalars(select(V13Unit).where(V13Unit.import_id == import_id)))
    verified = await current_verification_records(db, store, units)
    blocked = set(
        await db.scalars(
            select(V13Issue.unit_index_id).where(
                V13Issue.import_id == import_id, V13Issue.status == "OPEN"
            )
        )
    )
    eligible = [
        u
        for u in units
        if u.id in verified
        and u.id not in blocked
        and (not body.target or body.target == u.id)
        and (
            not u.pilot_ref
            or (store.read_json(u.pilot_ref).get("audit") or {}).get("revision")
            != (u.final_revision or u.content_revision)
        )
    ]
    if not eligible:
        raise ApiError(409, "NO_SAMPLE", "没有符合条件的未抽查通过题")
    unit = secrets.choice(eligible)
    await assert_assignment_compatible(db, expert, [unit], "EXPERT")
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    if history.get("audit"):
        history.setdefault("archived", []).append(history["audit"])
    history["audit"] = {
        "revision": unit.final_revision or unit.content_revision,
        "mode": "TARGETED" if body.target else "RANDOM",
        "expert": expert.id,
        "reverse": bool(secrets.randbits(1)),
        "at": now().isoformat(),
        "pool_size": len(eligible),
    }
    unit.pilot_ref = store.put_json(history)
    mark_exposure(db, expert, unit, None, "PILOT_AUDIT")
    audit(db, request, actor.id, "V13_AUDIT_SAMPLE", unit.id)
    return {"unit_index_id": unit.id}


@router.post("/units/{uid}/audit-result")
async def finding(
    uid: str, body: Finding, request: Request, actor: Actor, db: Db
) -> dict[str, str]:
    require_role(actor, "arbitrator")
    unit = await db.get(V13Unit, uid)
    if not unit:
        raise ApiError(404, "NOT_FOUND", "未找到题目")
    await get_import(db, unit.import_id, lock=True)
    await db.refresh(unit)
    await business_access(db, actor, unit.import_id)
    store = store_for(request)
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    check = history.get("audit") or {}
    if check.get("expert") != actor.id:
        raise ApiError(403, "NOT_ASSIGNED", "仅指定专家可提交")
    if check.get("result") or check["revision"] != (unit.final_revision or unit.content_revision):
        raise ApiError(409, "AUDIT_FROZEN", "已封存或已换版")
    if not body.reason.strip() or (
        not unit.final_revision and (body.error_a != body.error_b or body.better in {"A", "B"})
    ):
        raise ApiError(422, "INVALID_RESULT", "请核对理由及误改判断")
    preferred = "A" if check["reverse"] else "B"
    error = body.error_a if check["reverse"] else body.error_b
    check["result"] = {
        **body.model_dump(),
        "error": error,
        "introduced": error and body.error_a != body.error_b,
        "at": now().isoformat(),
        "change": body.better
        if body.better in {"SAME", "INSUFFICIENT"}
        else "IMPROVED"
        if body.better == preferred
        else "WORSE",
    }
    if error:
        db.add(
            V13Issue(
                import_id=unit.import_id,
                unit_index_id=uid,
                actor_id=actor.id,
                record_ref=store.put_json(
                    {
                        "reason": body.reason,
                        "content_revision": check["revision"],
                        "created_at": now().isoformat(),
                        "category": "AUDIT",
                    }
                ),
            )
        )
    unit.pilot_ref = store.put_json(history)
    audit(db, request, actor.id, "V13_AUDIT_RESULT", unit.id)
    return {"status": "SEALED"}


class Pool(StrictModel):
    expert_id: str
    comparison: Comparison
    version: int = Field(ge=1)


class Grades(StrictModel):
    grades: dict[str, StrictInt]
    reason: str = Field(min_length=1)


@router.post("/units/{uid}/pool")
async def pool(uid: str, body: Pool, request: Request, actor: Actor, db: Db) -> dict[str, int]:
    require_role(actor, "lead")
    unit = await pilot_unit(db, actor, uid)
    store = store_for(request)
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    versions = history.get("versions", [])
    if len(versions) != body.version or not versions:
        raise ApiError(409, "STALE_VERSION", "请先确认最新试验附件")
    original = versions[-1]["body"]
    if original["revision"] != (unit.final_revision or unit.content_revision):
        raise ApiError(409, "STALE_VERSION", "题目已换版")
    runs = body.comparison
    if any(len(set(run.ranking)) != len(run.ranking) for run in runs.systems.values()):
        raise ApiError(422, "INVALID_RUN", "排序内文档不能重复")
    candidates = {doc for run in runs.systems.values() for doc in run.ranking[: runs.k]}
    source = store.read_json(unit.final_ref or unit.source_ref)
    docs = sorted(candidates.difference(original["grades"]))
    if not docs or not set(docs) <= {d["doc_id"] for d in source.get("contexts", [])}:
        raise ApiError(422, "INVALID_POOL", "无待判文档或材料未授权，新增原文须先由 S3 签发")
    expert = await db.get(User, body.expert_id)
    if (
        not expert
        or not expert.active
        or "arbitrator" not in expert.roles
        or actor.person_id == expert.person_id
    ):
        raise ApiError(422, "INDEPENDENT_EXPERT", "须指定独立专家")
    await lock_scope(db, "v13-person:" + expert.person_id)
    await business_access(db, expert, unit.import_id)
    await assert_assignment_compatible(db, expert, [unit], "EXPERT")
    previous = history.get("supplement")
    if previous:
        history.setdefault("past_pools", []).append(previous)
    secrets.SystemRandom().shuffle(docs)
    history["supplement"] = {
        "docs": docs,
        "at": now().isoformat(),
        "expert": expert.id,
        "revision": original["revision"],
        "version": body.version,
        "runs": runs.model_dump(),
    }
    unit.pilot_ref = store.put_json(history)
    mark_exposure(db, expert, unit, None, "ANONYMOUS_POOL")
    audit(db, request, actor.id, "V13_POOL_ASSIGNED", uid)
    return {"pending": len(docs)}


@router.post("/units/{uid}/pool-result")
async def pool_result(
    uid: str, body: Grades, request: Request, actor: Actor, db: Db
) -> dict[str, int]:
    require_role(actor, "arbitrator")
    unit = await db.get(V13Unit, uid)
    if not unit:
        raise ApiError(404, "NOT_FOUND", "未找到题目")
    await get_import(db, unit.import_id, lock=True)
    await db.refresh(unit)
    await business_access(db, actor, unit.import_id)
    store = store_for(request)
    history = store.read_json(unit.pilot_ref) if unit.pilot_ref else {}
    extra = history.get("supplement") or {}
    if extra.get("expert") != actor.id:
        raise ApiError(403, "NOT_ASSIGNED", "仅指定专家可补判")
    versions = history["versions"]
    if (
        extra.get("result")
        or extra["version"] != len(versions)
        or extra["revision"] != (unit.final_revision or unit.content_revision)
    ):
        raise ApiError(409, "STALE_VERSION", "已封存或题目已换版")
    if (
        not body.reason.strip()
        or set(body.grades) != {str(i) for i in range(len(extra["docs"]))}
        or any(type(v) is not int or v not in range(4) for v in body.grades.values())
    ):
        raise ApiError(422, "GRADE_REQUIRED", "请逐篇填写 0 至 3 级及理由")
    original = versions[-1]["body"]
    grades = {
        **original["grades"],
        **{doc: body.grades[str(i)] for i, doc in enumerate(extra["docs"])},
    }
    updated = {**original, "grades": grades, "reason": body.reason, "version": len(versions)}
    stamp = now().isoformat()
    versions.append({"body": updated, "by": actor.id, "at": stamp})
    comparison = Comparison.model_validate(extra["runs"])
    extra["result"] = {
        "at": stamp,
        "reason": body.reason,
        "scores": [
            {
                k: evaluate(Attachment.model_validate(v), run, comparison.k)
                for k, run in comparison.systems.items()
            }
            for v in (original, updated)
        ],
    }
    unit.pilot_ref = store.put_json(history)
    audit(db, request, actor.id, "V13_POOL_SEALED", uid)
    return {"version": len(versions)}


@router.get("/imports/{import_id}/feedback-change/{baseline}")
async def feedback_change(
    import_id: str, baseline: str, request: Request, actor: Actor, db: Db
) -> dict[str, Any]:
    require_role(actor, "lead", "auditor")
    if import_id == baseline:
        raise ApiError(422, "SAME_IMPORT", "请选择不同批次")
    for batch_id in sorted([import_id, baseline]):
        await get_import(db, batch_id, lock=True)
    reports = {
        key: await feedback(key, request, actor, db) for key in sorted([import_id, baseline])
    }

    def summarize(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for group in report["groups"]:
            buckets.setdefault((group["dataset"], group["difficulty"]), []).extend(group["units"])
        return {
            key: {
                "units": len(rows),
                "recorded": sum(r["recorded"] for r in rows),
                "revision_count": sum(r["revision_count"] for r in rows),
                "rates": {
                    kind: ratio(
                        sum(any(d["kind"] == kind for d in r["defects"]) for r in rows),
                        sum(r["recorded"] for r in rows),
                    )
                    for kind in {d["kind"] for r in rows for d in r["defects"]}
                },
            }
            for key, rows in buckets.items()
        }

    old, new = summarize(reports[baseline]), summarize(reports[import_id])
    groups = []
    for key in sorted(old.keys() & new.keys()):
        before, after = old[key], new[key]
        changes = {}
        for kind in before["rates"].keys() | after["rates"].keys():
            a = before["rates"].get(kind, ratio(0, before["recorded"]))["value"]
            b = after["rates"].get(kind, ratio(0, after["recorded"]))["value"]
            changes[kind] = b - a if a is not None and b is not None else None
        groups.append(
            {
                "dataset": key[0],
                "difficulty": key[1],
                "before": before,
                "after": after,
                "defect_rate_change": changes,
            }
        )
    return {"baseline": baseline, "current": import_id, "matched_groups": groups}
