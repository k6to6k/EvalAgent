"""Prevent exact reuse of published exercises in formal work."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select

from ..db import lock_scope
from ..models_v13 import V13LearningRecord, V13Unit
from ..security import ApiError, Db
from .content_store import ContentStore


def normalized(text: str) -> str:
    return "".join(text.split()).casefold()


def production_text(units: Iterable[dict[str, Any]]) -> set[str]:
    return {
        normalized(text)
        for unit in units
        for text in [
            unit.get("question"),
            unit.get("text"),
            unit.get("chunk"),
            *unit.get("paraphrases", []),
            *(doc.get("text") for doc in unit.get("contexts", [])),
        ]
        if isinstance(text, str) and text.strip()
    }


async def check_exercise_isolated(db: Db, store: ContentStore, exercise: dict[str, Any]) -> None:
    await lock_scope(db, "v13-learning-source-isolation")
    practice = {normalized(exercise["prompt"]), normalized(exercise["material"])}
    refs = await db.scalars(select(V13Unit.source_ref))
    for ref in refs:
        if practice & production_text([store.read_json(ref)]):
            raise ApiError(409, "EXERCISE_PRODUCTION_COLLISION", "练习教材与正式题目或材料重合")


async def check_import_isolated(db: Db, store: ContentStore, units: list[dict[str, Any]]) -> None:
    await lock_scope(db, "v13-learning-source-isolation")
    refs = list(
        await db.scalars(
            select(V13LearningRecord.record_ref).where(V13LearningRecord.kind == "EXERCISE")
        )
    )
    if not refs:
        return
    source = production_text(units)
    for ref in refs:
        exercise = store.read_json(ref)
        if source & {normalized(exercise["prompt"]), normalized(exercise["material"])}:
            raise ApiError(
                409, "EXERCISE_PRODUCTION_COLLISION", "导入材料与已发布练习重合，请使用独立来源"
            )
