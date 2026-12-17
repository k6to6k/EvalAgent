"""Grade-only changes from paired, sealed reviews of one frozen candidate."""

from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..domain import v13
from ..domain.contracts import canonical_sha256
from ..domain.errors import DomainError
from ..models import User, now
from ..models_v13 import V13Batch, V13Issue, V13QualityAction, V13Revision, V13Unit, V13Verification
from ..security import ApiError
from .content_store import ContentStore
from .workflow_v13 import verification_record


def grades(source: dict[str, Any]) -> dict[str, int]:
    gold = source.get("gold") or {}
    return v13.grade_map(gold.get("relevance_grades")) | v13.grade_map(
        gold.get("ranking_annotations")
    )


def propose(
    source: dict[str, Any], values: list[dict[str, Any]]
) -> tuple[list[dict[str, int]], bool]:
    original = grades(source)
    decisions = []
    clean = True
    for value in values:
        assessments = value.get("evidence_assessments", {})
        decision = {
            k: -1 if a["intent"] == "REMOVE" else a["grade"] for k, a in assessments.items()
        }
        decisions.append(decision)
        if (
            set(decision) != set(original)
            or value["verdict"] == "RETURNED"
            or v13.review_requires_revision(source, {**value, "evidence_assessments": {}})
            or any(x in {"ADD", "DISPUTE"} for x in value.get("fact_decisions", {}).values())
            or any(x["action"] != "EXPLAIN" for x in value.get("fact_changes", {}).values())
            or (value["verdict"] == "NEEDS_REVISION" and decision == original)
        ):
            clean = False
    return decisions, clean


def update_gold(source: dict[str, Any], final: dict[str, int]) -> dict[str, Any]:
    if set(final) != set(grades(source)) or any(
        type(g) is not int or g not in range(-1, 4) for g in final.values()
    ):
        raise ApiError(422, "GRADE_SCOPE_INVALID", "须逐篇确认同一版文档，等级为 0 至 3 或移除")
    candidate = deepcopy(source)
    gold = candidate["gold"]
    ordered: list[dict[str, Any]] = [
        {"doc_id": key, "grade": final[key]} for key in grades(source) if final[key] >= 0
    ]
    gold["relevance_grades"] = [d for d in ordered if d["grade"] >= 2]
    gold["gold_doc_ids"] = [d["doc_id"] for d in gold["relevance_grades"]]
    gold["ranking_annotations"] = [d for d in ordered if d["grade"] <= 1]
    if "gold_spans" in gold:
        gold["gold_spans"] = [s for s in gold["gold_spans"] if s["doc_id"] in gold["gold_doc_ids"]]
    v13.validate_unit(candidate)
    return candidate


async def apply_grades(
    db: AsyncSession,
    store: ContentStore,
    unit: V13Unit,
    actor: User,
    context: dict[str, Any],
    final: dict[str, int],
    expert: dict[str, Any] | None = None,
) -> None:
    batch = await db.get(V13Batch, context["batch_id"])
    if (
        not batch
        or batch.state not in {"REVIEW_OPEN", "OBSERVED"}
        or unit.final_revision
        or await db.scalar(
            select(V13Revision.id)
            .where(V13Revision.unit_index_id == unit.id, V13Revision.status == "PENDING")
            .limit(1)
        )
    ):
        raise ApiError(409, "GRADE_SOURCE_CHANGED", "已有其他修订或已换轮，不能覆盖旧记录")
    source = store.read_json(unit.source_ref)
    old = grades(source)
    if final != old:
        candidate = update_gold(source, final)
        unit.final_ref = store.put_json(candidate)
        unit.final_revision = canonical_sha256(candidate)
    revision = unit.final_revision or unit.content_revision
    signatures = context["signatures"]
    evidence = {
        "unit_index_id": unit.id,
        "unit_id": unit.unit_id,
        "content_revision": unit.content_revision,
        "final_revision": revision,
        "previous_grades": old,
        "final_grades": final,
        "resolution": "KEEP_SOURCE" if old == final else "REVISED_GRADES",
        "method": "EXPERT" if expert else "DUAL_CONSENSUS",
        "expert": expert,
        "dual_signatures": signatures,
    }
    record = {
        "kind": "DISAGREEMENT_REVIEW",
        "batch_id": batch.id,
        "reason": "专家裁决" if expert else "双人同版同等级",
        "actor_id": actor.id,
        "evidence": evidence,
        "created_at": now().isoformat(),
    }
    db.add(
        V13QualityAction(
            batch_id=batch.id,
            kind="DISAGREEMENT_REVIEW",
            actor_id=actor.id,
            record_ref=store.put_json(record),
        )
    )
    await verification_record(
        db,
        store,
        unit,
        actor,
        None,
        {
            "verdict": "VERIFIED",
            "dual_signatures": signatures,
            "primary_assignment_id": signatures[0]["assignment_id"],
            "grade_decision": evidence,
        },
        revision,
    )


async def reconcile(
    db: AsyncSession,
    store: ContentStore,
    unit: V13Unit,
    actor: User,
    batch: V13Batch,
    values: list[dict[str, Any]],
    signatures: list[dict[str, Any]],
    blind: list[dict[str, Any]],
    *,
    finalize: bool = True,
) -> str | None:
    source = store.read_json(unit.source_ref)
    proposals, grade_only = propose(source, values)
    original = grades(source)
    quality = [x.get("question_quality", "clear") for x in blind]
    grade_only = bool(original) and grade_only and all(q == "clear" for q in quality)
    grade_changed = any(proposal != original for proposal in proposals)
    verdicts = [v["verdict"] for v in values]
    compared = (
        "point_labels",
        "suggested_points",
        "evidence_changes",
        "fact_changes",
        "specialized_review",
        "expected_refusal",
        "absence_reason",
        "extraction",
    )

    def comparable(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: comparable(v)
                for k, v in value.items()
                if k not in {"reason", "evidence", "locators"}
            }
        if isinstance(value, list):
            return [comparable(v) for v in value]
        return value

    disagreements = [
        key for key in compared if comparable(values[0].get(key) or None) != comparable(values[1].get(key) or None)
    ]
    if quality[0] != quality[1]:
        disagreements.append("question_quality")
    conflict = proposals[0] != proposals[1] or verdicts[0] != verdicts[1] or bool(disagreements)
    if all(v == "VERIFIED" for v in verdicts) and not conflict and not grade_changed:
        return "VERIFIED"

    context = {
        "batch_id": batch.id,
        "signatures": signatures,
        "grade_only": grade_only,
        "proposals": proposals,
        "differences": disagreements,
    }
    if (
        grade_changed
        and grade_only
        and not conflict
        and all(v == "NEEDS_REVISION" for v in verdicts)
    ):
        try:
            update_gold(source, proposals[0])
        except DomainError:
            conflict = True
        else:
            if finalize:
                await apply_grades(db, store, unit, actor, context, proposals[0])
            return "CONSENSUS"

    if not conflict and ("incomplete" in quality or all(v == "RETURNED" for v in verdicts)):
        route = "MATERIAL"
    elif not conflict and not grade_changed:
        route = "REPAIR"
    else:
        route = "EXPERT"

    cases = await db.scalars(select(V13Issue).where(V13Issue.unit_index_id == unit.id))
    for issue in cases:
        record = store.read_json(issue.record_ref)
        old = record.get("pair_case", {})
        if old.get("batch_id") != batch.id:
            continue
        ruling = record.get("pending_ruling")
        if finalize and ruling and issue.status == "OPEN":
            expert = await db.get(User, ruling["expert_id"])
            if not expert:
                raise ApiError(409, "EXPERT_REQUIRED", "专家裁决人缺失")
            await apply_grades(db, store, unit, expert, old, ruling["final_grades"], ruling)
            issue.status, issue.resolver_id = "RESOLVED", expert.id
            issue.resolution_ref = store.put_json(
                {**ruling, "content_revision": unit.final_revision or unit.content_revision}
            )
        return str(old["route"])

    reasons = {
        "MATERIAL": "双方指出材料或题目不具备作业条件，请核对补材或退回安排。",
        "REPAIR": "双方确认需修订，请保留两份依据并提交新版复验。",
        "EXPERT": "双人复核意见不同或涉及无法直接采用的变更，请分派独立专家。",
    }
    context["route"] = route
    db.add(
        V13Issue(
            import_id=unit.import_id,
            unit_index_id=unit.id,
            actor_id=actor.id,
            record_ref=store.put_json(
                {
                    "category": "GRADE_REVIEW" if grade_changed else "PAIRED_REVIEW",
                    "reason": reasons[route],
                    "created_at": now().isoformat(),
                    "unit_id": unit.unit_id,
                    "content_revision": unit.content_revision,
                    "pair_case": context,
                    **({"grade_case": context} if grade_changed else {}),
                }
            ),
        )
    )
    return route


async def pair_result(
    db: AsyncSession,
    store: ContentStore,
    batch: V13Batch,
    unit: V13Unit,
    actor: User,
    *,
    finalize: bool = False,
) -> str | None:
    from ..models_v13 import V13Assignment
    from .workflow_v13 import current_submissions

    rows = list(
        await db.scalars(
            select(V13Assignment)
            .where(
                V13Assignment.batch_id == batch.id,
                V13Assignment.unit_index_id == unit.id,
                V13Assignment.active.is_(True),
            )
            .order_by(V13Assignment.seat)
        )
    )
    if [row.seat for row in rows] != ["A", "B"] or any(
        row.phase != "REVIEW"
        or row.status != "SEALED"
        or row.content_revision != unit.content_revision
        for row in rows
    ):
        return None
    submissions = {
        (s.assignment_id, s.phase): s
        for s in await db.scalars(current_submissions([row.id for row in rows]))
    }
    if len(submissions) != 4:
        return None
    signatures = []
    for row in rows:
        user = await db.get(User, row.user_id)
        if user is None:
            return None
        signatures.append(
            {
                "assignment_id": row.id,
                "seat": row.seat,
                "user_id": user.id,
                "person_id": user.person_id,
                "review_ref": submissions[row.id, "REVIEW"].payload_ref,
            }
        )
    if signatures[0]["person_id"] == signatures[1]["person_id"]:
        raise ApiError(409, "DISTINCT_PEOPLE_REQUIRED", "双标须由不同人员完成")
    decision = await reconcile(
        db,
        store,
        unit,
        actor,
        batch,
        [store.read_json(submissions[r.id, "REVIEW"].payload_ref) for r in rows],
        signatures,
        [store.read_json(submissions[r.id, "BLIND"].payload_ref) for r in rows],
        finalize=finalize,
    )
    if decision == "VERIFIED" and finalize:
        await verification_record(
            db,
            store,
            unit,
            actor,
            rows[0],
            {"verdict": "VERIFIED", "dual_signatures": signatures},
            unit.content_revision,
        )
    return decision


def validate_grade_change(
    source: dict[str, Any], final: dict[str, Any], record: dict[str, Any], decision: dict[str, Any]
) -> None:
    """Rebuild the only permitted delta from the frozen source and signed ruling."""
    signatures = record.get("dual_signatures", [])
    expert = decision.get("expert")
    if (
        decision.get("method") not in {"DUAL_CONSENSUS", "EXPERT"}
        or decision.get("resolution") != "REVISED_GRADES"
        or decision.get("unit_id") != source["unit_id"]
        or decision.get("content_revision") != canonical_sha256(source)
        or decision.get("final_revision") != record["content_revision"]
        or decision.get("previous_grades") != grades(source)
        or decision.get("dual_signatures") != signatures
        or len(signatures) != 2
        or len({s["person_id"] for s in signatures}) != 2
        or (decision["method"] == "EXPERT") != bool(expert)
        or (
            expert
            and (
                expert.get("action") != "REVISE"
                or not expert.get("citation")
                or expert.get("final_grades") != decision["final_grades"]
                or expert.get("expert_id") != record["annotator"]
                or record["person_id"] in {s["person_id"] for s in signatures}
            )
        )
        or canonical_sha256(final) != record["content_revision"]
        or update_gold(source, decision["final_grades"]) != final
    ):
        raise ValueError("Invalid S4 grade-only change")


def signed_grade_change(
    store: ContentStore, unit: V13Unit, verification: V13Verification | None
) -> dict[str, Any] | None:
    if not verification or not unit.final_revision or not unit.final_ref:
        return None
    record = store.read_json(verification.record_ref)
    decision = store.read_json(record["review_ref"]).get("grade_decision")
    if not isinstance(decision, dict):
        return None
    try:
        validate_grade_change(
            store.read_json(unit.source_ref), store.read_json(unit.final_ref), record, decision
        )
    except (KeyError, TypeError, ValueError, ApiError, DomainError) as exc:
        raise ApiError(
            409, "GRADE_DECISION_INVALID", "等级裁决与签署版本不一致，请核对原始双标"
        ) from exc
    return decision
