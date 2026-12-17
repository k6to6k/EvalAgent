"""Practice uses synthetic material and never becomes production verification."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field, StrictBool, StrictInt, StringConstraints
from sqlalchemy import or_, select

from ..db import lock_scope
from ..domain.v13 import QUOTAS
from ..models import User
from ..models_v13 import V13Assignment, V13Batch, V13LearningRecord, V13Unit
from ..schemas_v13 import StrictModel
from ..security import Actor, ApiError, Db, require_role
from ..services.common import audit
from ..services.learning_v13 import check_exercise_isolated
from ..services.workflow_v13 import business_access, current_submissions, get_batch, store_for

router = APIRouter()
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
LearningTopic = Literal["FACTS", "EVIDENCE", "QUESTION", "SPECIALIZED", "PROCESS"]


class ExerciseCreate(StrictModel):
    dataset: str
    manual_version: Text
    title: Text
    prompt: Text
    material: Text
    options: list[Text] = Field(min_length=2, max_length=6)
    correct_index: StrictInt = Field(ge=0, le=5)
    explanation: Text
    topic: LearningTopic
    synthetic: StrictBool


class ExerciseAttempt(StrictModel):
    choice: StrictInt = Field(ge=0, le=5)
    reason: Text


class PersonalFeedback(StrictModel):
    assignment_id: str
    topic: LearningTopic
    finding: Text
    next_step: Text
    exercise_id: str | None = None


@router.get("/learning")
async def learning_hub(
    request: Request, actor: Actor, db: Db, dataset: str | None = Query(None, max_length=20)
) -> dict[str, Any]:
    require_role(actor, "lead", "auditor", "annotator")
    projects = await db.scalars(
        select(V13LearningRecord)
        .where(
            or_(
                V13LearningRecord.kind == "EXERCISE", V13LearningRecord.person_id == actor.person_id
            )
        )
        .order_by(V13LearningRecord.created_at.desc(), V13LearningRecord.id)
    )
    store = store_for(request)
    records = list(projects)
    attempts = {
        r.exercise_id: store.read_json(r.record_ref) for r in records if r.kind == "ATTEMPT"
    }
    exercises, feedback = [], []
    for row in records:
        if row.kind == "EXERCISE":
            value = store.read_json(row.record_ref)
            if dataset and value["dataset"] != dataset:
                continue
            exercises.append(
                {
                    "id": row.id,
                    **{
                        key: value[key]
                        for key in (
                            "title",
                            "prompt",
                            "material",
                            "options",
                            "dataset",
                            "manual_version",
                            "topic",
                        )
                    },
                    "attempt": attempts.get(row.id),
                }
            )
        if row.kind == "FEEDBACK":
            value = store.read_json(row.record_ref)
            if not dataset or value["dataset"] == dataset:
                feedback.append({"id": row.id, "created_at": row.created_at.isoformat(), **value})
    graded = [item["attempt"] for item in exercises if item["attempt"]]
    return {
        "exercises": exercises,
        "feedback": feedback,
        "attempted": len(graded),
        "matched": sum(item["correct"] for item in graded),
    }


@router.post("/learning/exercises", status_code=201)
async def publish_exercise(
    body: ExerciseCreate, request: Request, actor: Actor, db: Db
) -> dict[str, str]:
    require_role(actor, "lead")
    if (
        body.dataset not in QUOTAS
        or not body.synthetic
        or body.correct_index >= len(body.options)
        or len(set(body.options)) != len(body.options)
    ):
        raise ApiError(
            422, "EXERCISE_INVALID", "请选择有效题型，使用独立合成材料并填写不同选项和有效标准项"
        )
    store = store_for(request)

    await check_exercise_isolated(db, store, body.model_dump())
    row = V13LearningRecord(
        kind="EXERCISE", actor_id=actor.id, record_ref=store.put_json(body.model_dump())
    )
    db.add(row)
    await db.flush()
    audit(db, request, actor.id, "V13_EXERCISE_PUBLISHED", row.id)
    return {"id": row.id}


@router.post("/learning/exercises/{exercise_id}/attempt")
async def submit_attempt(
    exercise_id: str, body: ExerciseAttempt, request: Request, actor: Actor, db: Db
) -> dict[str, Any]:
    require_role(actor, "annotator")
    await lock_scope(db, f"v13-practice:{actor.person_id}:{exercise_id}")
    exercise = await db.get(V13LearningRecord, exercise_id)
    if not exercise or exercise.kind != "EXERCISE":
        raise ApiError(404, "NOT_FOUND", "练习不存在")
    store = store_for(request)
    prior = await db.scalar(
        select(V13LearningRecord).where(
            V13LearningRecord.exercise_id == exercise_id,
            V13LearningRecord.person_id == actor.person_id,
            V13LearningRecord.kind == "ATTEMPT",
        )
    )
    if prior:
        result: dict[str, Any] = store.read_json(prior.record_ref)
        if result["choice"] == body.choice and result["reason"] == body.reason:
            return result
        raise ApiError(409, "EXERCISE_ALREADY_SEALED", "本人练习已封存")
    expected = store.read_json(exercise.record_ref)
    if body.choice >= len(expected["options"]):
        raise ApiError(422, "EXERCISE_CHOICE_INVALID", "请选择该练习提供的选项")
    result = {
        **body.model_dump(),
        "correct": body.choice == expected["correct_index"],
        "correct_index": expected["correct_index"],
        "explanation": expected["explanation"],
    }
    row = V13LearningRecord(
        kind="ATTEMPT",
        actor_id=actor.id,
        person_id=actor.person_id,
        exercise_id=exercise_id,
        record_ref=store.put_json(result),
    )
    db.add(row)
    await db.flush()
    audit(db, request, actor.id, "V13_EXERCISE_ATTEMPT_SEALED", row.id)
    return result


@router.post("/learning/feedback", status_code=201)
async def record_feedback(
    body: PersonalFeedback, request: Request, actor: Actor, db: Db
) -> dict[str, str]:
    require_role(actor, "lead")
    assignment = await db.get(V13Assignment, body.assignment_id)
    if not assignment:
        raise ApiError(404, "NOT_FOUND", "标注任务不存在")
    batch: V13Batch = await get_batch(db, assignment.batch_id, lock=True)
    await business_access(db, actor, batch.import_id)
    if batch.state not in {"OBSERVED", "VERIFICATION_SEALED", "RETURNED_TO_S2"}:
        raise ApiError(409, "FEEDBACK_NOT_READY", "请在本轮封存后发布个人作业反馈")
    phases = {row.phase for row in await db.scalars(current_submissions([assignment.id]))}
    if not assignment.active or phases != {"BLIND", "REVIEW"}:
        raise ApiError(409, "FEEDBACK_NOT_READY", "反馈须绑定本轮完成的有效任务")
    person = await db.get(User, assignment.user_id)
    unit = await db.get(V13Unit, assignment.unit_index_id)
    if not person or not unit:
        raise ApiError(404, "NOT_FOUND", "标注记录不完整")
    store = store_for(request)
    if body.exercise_id:
        exercise = await db.get(V13LearningRecord, body.exercise_id)
        if (
            not exercise
            or exercise.kind != "EXERCISE"
            or store.read_json(exercise.record_ref)["dataset"] != unit.dataset
        ):
            raise ApiError(422, "FEEDBACK_EXERCISE_INVALID", "只能推荐同题型的隔离练习")
    entry = {
        "topic": body.topic,
        "finding": body.finding,
        "next_step": body.next_step,
        "exercise_id": body.exercise_id,
        "dataset": unit.dataset,
        "unit_id": unit.unit_id,
        "manual_version": batch.manual_version,
    }
    row = V13LearningRecord(
        kind="FEEDBACK",
        actor_id=actor.id,
        person_id=person.person_id,
        assignment_id=assignment.id,
        record_ref=store.put_json(entry),
    )
    db.add(row)
    await db.flush()
    audit(db, request, actor.id, "V13_PERSONAL_FEEDBACK_PUBLISHED", row.id)
    return {"id": row.id}
