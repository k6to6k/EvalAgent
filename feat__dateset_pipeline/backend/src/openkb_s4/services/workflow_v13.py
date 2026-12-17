"""Shared dual-track policy. No source, answer or submitted text is stored in SQL."""

from collections.abc import Sequence
from typing import Any

from fastapi import Request
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import lock_scope
from ..domain.contracts import canonical_sha256
from ..domain.errors import DomainError
from ..domain.profiles_v13 import validate_snapshot
from ..domain.v13 import DUAL_GATE, DUAL_PASS, PRE_CHECKLIST_FORMAL_BLOCKERS
from ..models import Exposure, Job, User, now
from ..models_handoff_v13 import V13Handoff
from ..models_v13 import (
    V13Assignment,
    V13Batch,
    V13Draft,
    V13Exposure,
    V13Import,
    V13Issue,
    V13ProfileRevision,
    V13QualityAction,
    V13Revision,
    V13Submission,
    V13Unit,
    V13Verification,
)
from ..security import ApiError, require_role
from .content_store import ContentStore

BLIND_FIELDS = frozenset({"unit_id", "dataset", "difficulty", "question", "paraphrases", "text", "chunk",
                          "corpus_id", "text_digest", "schema_version", "acl_context", "time_context",
                          "scope_context", "payload", "carrier_doc_text"})
CONTEXT_FIELDS = frozenset({"doc_id", "text", "title", "sha256", "version", "page", "start", "end",
                            "license", "source_url", "valid_from", "valid_until", "acl_context"})


def store_for(request: Request) -> ContentStore:
    return ContentStore(request.app.state.settings.data_dir / "controlled")


def split_unit(unit: dict[str, Any], round_number: int = 1) -> tuple[dict[str, Any], dict[str, Any]]:
    """Use a positive BLIND allowlist, never merely remove a top-level gold field.

    规范 §3.2: paraphrases 是题面而非金标，随 question 一起进入盲标；当轮题面由
    case_question 按批次轮次于原文与变体间轮换。
    """
    from ..domain.v13 import case_question

    material = {key: value for key, value in unit.items() if key in BLIND_FIELDS}
    if unit.get("dataset", "").startswith("SEC-") and isinstance(unit.get("acl_context"), dict):
        material["acl_context"] = {key: value for key, value in unit["acl_context"].items()
                                   if key in {"query_role", "doc_required_role", "role_mapping_source"}}
    material["question"] = case_question(unit, round_number)
    material["contexts"] = [{key: value for key, value in doc.items() if key in CONTEXT_FIELDS}
                            for doc in unit.get("contexts", [])]
    concealed = {key: value for key, value in unit.items() if key not in material}
    if "acl_context" in material and unit.get("dataset", "").startswith("SEC-"):
        concealed["acl_context"] = unit["acl_context"]
    return material, concealed


def family_keys(unit: dict[str, Any]) -> list[str]:
    keys = {unit["unit_id"]}
    for field in ("source_case_ids", "family_keys"):
        for value in unit.get(field, []):
            keys.add(str(value))
    metadata = unit.get("metadata", {})
    for field in ("source_case_ids", "family_keys"):
        keys.update(str(value) for value in metadata.get(field, []))
    for field in ("pair_id", "paired_unit_id", "source_case_id"):
        value = unit.get(field) or metadata.get(field)
        if value:
            keys.add(str(value))
    return sorted(keys)


def family_components(families: list[list[str]]) -> dict[str, set[str]]:
    """Union known lineage, including intermediates with no current assignment."""
    parent: dict[str, str] = {}

    def find(key: str) -> str:
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for family in families:
        if not family:
            continue
        first = find(family[0])
        for key in family[1:]:
            parent[find(key)] = first
    groups: dict[str, set[str]] = {}
    for key in parent:
        groups.setdefault(find(key), set()).add(key)
    return {key: groups[find(key)] for key in parent}


def family_scope(keys: set[str], families: list[list[str]]) -> set[str]:
    components = family_components(families)
    return {related for key in keys for related in components.get(key, {key})}


async def hidden_import_ids(db: AsyncSession, actor: User) -> set[str]:
    own_families = (await db.scalars(select(V13Unit.family_keys).join(V13Assignment,
        V13Assignment.unit_index_id == V13Unit.id).where(V13Assignment.user_id == actor.id))).all()
    if not own_families:
        return set()
    indexed = (await db.execute(select(V13Unit.import_id, V13Unit.family_keys))).all()
    scope = family_scope({key for family in own_families for key in family}, [family for _, family in indexed])
    return {identity for identity, family in indexed if scope.intersection(family)}


async def get_import(db: AsyncSession, import_id: str, lock: bool = False, *, include_cancelled: bool = False) -> V13Import:
    query = select(V13Import).where(V13Import.id == import_id)
    row = await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if row is None or (row.status == "CANCELLED" and not include_cancelled):
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    return row


async def business_access(db: AsyncSession, actor: User, import_id: str) -> None:
    require_role(actor, "lead", "auditor", "arbitrator")
    if import_id in await hidden_import_ids(db, actor):
        raise ApiError(403, "PARTICIPANT_RESTRICTED", "本人曾参与该来源或关联材料族作业，不能读取受限运营材料")


async def get_batch(db: AsyncSession, batch_id: str, lock: bool = False, *, include_cancelled: bool = False) -> V13Batch:
    query = select(V13Batch).where(V13Batch.id == batch_id)
    if lock:
        # Source cancellation and all plan writes must acquire the source first.
        import_id = await db.scalar(select(V13Batch.import_id).where(V13Batch.id == batch_id))
        if import_id is None:
            raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
        await get_import(db, import_id, lock=True, include_cancelled=True)
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None or (row.state == "CANCELLED" and not include_cancelled):
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    return row


def plan_cancelled() -> ApiError:
    return ApiError(410, "PLAN_CANCELLED", "运营已删除此计划，本题已撤下，无需继续作答。")


def task_paused() -> ApiError:
    return ApiError(409, "TASK_PAUSED", "运营已暂停本题所属的批次或计划，请等待恢复后继续作答。")


async def assert_unexposed(db: AsyncSession, user: User, units: list[V13Unit]) -> None:
    await lock_scope(db, "v13-person:" + user.person_id)
    if "admin" in user.roles:
        raise ApiError(422, "TRUSTED_ADMIN_NOT_BLIND", "受信任系统管理员不能同时登记为隔离盲答人员")
    families = list((await db.scalars(select(V13Unit.family_keys))).all())
    keys = family_scope({key for unit in units for key in unit.family_keys}, families)
    exposed = await db.scalar(select(V13Exposure.id).where(V13Exposure.person_id == user.person_id,
                              V13Exposure.family_key.in_(keys)).limit(1))
    historical = (await db.scalars(select(Exposure).where(Exposure.user_id == user.id))).all()
    if exposed or any(keys.intersection(item.family_keys) for item in historical):
        raise ApiError(409, "MATERIAL_ALREADY_EXPOSED", "该人员已接触同族草案，不能作为首次独立作答人员")


async def annotator(db: AsyncSession, user_id: str) -> User:
    user = await db.get(User, user_id)
    if user is None or not user.active or "annotator" not in user.roles:
        raise ApiError(422, "ANNOTATOR_REQUIRED", "分配对象须为有效核实员账号")
    return user


async def assert_assignment_compatible(db: AsyncSession, user: User, units: list[V13Unit], kind: str) -> None:
    await assert_unexposed(db, user, units)
    other = (await db.scalars(select(V13Assignment).join(V13Batch,
        V13Batch.id == V13Assignment.batch_id).where(V13Batch.workflow_kind != kind,
        V13Assignment.user_id == user.id))).all()
    other_units = (await db.scalars(select(V13Unit).where(V13Unit.id.in_([row.unit_index_id for row in other])))).all()
    keys = family_scope({key for unit in units for key in unit.family_keys},
                        list((await db.scalars(select(V13Unit.family_keys))).all()))
    if any(keys.intersection(unit.family_keys) for unit in other_units):
        raise ApiError(409, "OBSERVATION_PRIMARY_CONFLICT", "主核实与首次观测不能复用同族人员，需先确认复用协议")


async def assignment_eligibility(db: AsyncSession, user: User, units: list[V13Unit], kind: str) -> dict[str, Any]:
    """Preflight report for the plan UI: why a person can or cannot take these
    units as a first blind pass. Mirrors assert_unexposed/assert_assignment_compatible
    but collects reasons instead of raising, and takes no advisory lock."""
    reasons: list[str] = []
    if "admin" in user.roles:
        return {"eligible": False, "reasons": ["受信任系统管理员不能兼任隔离盲答人员"]}
    families = list((await db.scalars(select(V13Unit.family_keys))).all())
    keys = family_scope({key for unit in units for key in unit.family_keys}, families)
    exposed = await db.scalar(select(V13Exposure.id).where(V13Exposure.person_id == user.person_id,
                              V13Exposure.family_key.in_(keys)).limit(1))
    historical = (await db.scalars(select(Exposure).where(Exposure.user_id == user.id))).all()
    if exposed or any(keys.intersection(item.family_keys) for item in historical):
        reasons.append("该人员已接触同族草案，不能作为首次独立作答人员")
    other = (await db.scalars(select(V13Assignment).join(V13Batch,
        V13Batch.id == V13Assignment.batch_id).where(V13Batch.workflow_kind != kind,
        V13Assignment.user_id == user.id))).all()
    other_units = (await db.scalars(select(V13Unit).where(V13Unit.id.in_([row.unit_index_id for row in other])))).all()
    if any(keys.intersection(unit.family_keys) for unit in other_units):
        reasons.append("主核实与首次观测不能复用同族人员，需先确认复用协议")
    return {"eligible": not reasons, "reasons": reasons}


def mark_exposure(db: AsyncSession, user: User, unit: V13Unit, assignment_id: str | None,
                  reason: str) -> None:
    for key in unit.family_keys:
        db.add(V13Exposure(person_id=user.person_id, family_key=key,
                           assignment_id=assignment_id, reason=reason))


async def task_view(db: AsyncSession, assignment: V13Assignment, batch: V13Batch,
                    unit: V13Unit, *, paused: bool | None = None) -> dict[str, Any]:
    if paused is None:
        paused = bool(await db.scalar(select(V13Issue.id).where(V13Issue.unit_index_id == unit.id,
                                      V13Issue.status == "OPEN").limit(1)))
    return {"id": assignment.id, "batch_id": batch.id, "import_id": batch.import_id, "unit_index_id": unit.id,
            "unit_id": unit.unit_id, "dataset": unit.dataset, "workflow_kind": batch.workflow_kind,
            "phase": assignment.phase, "status": assignment.status, "paused": paused,
            "content_revision": assignment.content_revision, "profile_version": batch.profile_version,
            "manual_version": batch.manual_version, "review_version": "openkb.s4-review.v3",
            "active": assignment.active, "round": batch.round}


async def own_task(db: AsyncSession, actor: User, assignment_id: str,
                   lock: bool = False) -> tuple[V13Assignment, V13Batch, V13Unit]:
    require_role(actor, "annotator")
    row = await db.get(V13Assignment, assignment_id)
    if row is None or row.user_id != actor.id:
        raise ApiError(404, "NOT_FOUND", "资源不可见或不存在")
    batch = await get_batch(db, row.batch_id, lock, include_cancelled=True)
    if batch.state == "CANCELLED":
        raise plan_cancelled()
    imported = await get_import(db, batch.import_id)
    if batch.tasks_paused_at or imported.tasks_paused_at:
        raise task_paused()
    if lock:
        await db.refresh(row)
    unit = await db.get(V13Unit, row.unit_index_id)
    if unit is None:
        raise ApiError(409, "CONTENT_MISSING", "冻结原文引用缺失")
    return row, batch, unit


async def assert_task_writable(db: AsyncSession, assignment: V13Assignment,
                               batch: V13Batch, unit: V13Unit, phase: str,
                               store: ContentStore | None = None) -> None:
    imported = await get_import(db, batch.import_id)
    if imported.status == "RETURNED_TO_S2" or batch.state in {"RETURNED_TO_S2", "CANCELLED", "SUPERSEDED"}:
        raise ApiError(409, "BATCH_CLOSED", "原批已退回或终止，必须保留原记录并新建有效流程")
    if not assignment.active:
        raise ApiError(409, "ASSIGNMENT_REPLACED", "分配已失效；原始封存保留")
    if assignment.phase != phase or assignment.status != "OPEN":
        raise ApiError(409, "PHASE_CONFLICT", "当前阶段不允许提交，请刷新任务")
    await assert_frozen_profile(db, batch, store)
    if await db.scalar(select(V13Issue.id).where(V13Issue.unit_index_id == unit.id,
                        V13Issue.status == "OPEN").limit(1)):
        raise ApiError(409, "MATERIAL_BLOCKED", "材料工单未解决，任务暂停")


async def review_edit_block(db: AsyncSession, assignment: V13Assignment, batch: V13Batch) -> str | None:
    if batch.sample_ledger.get("algorithm_version") == DUAL_GATE:
        return "双标首轮封存后保留原始判断，需更正请发起修订。"
    if not assignment.active or assignment.phase != "REVIEW" or assignment.status != "SEALED":
        return "当前任务状态不允许修改封存复核。"
    imported = await get_import(db, batch.import_id)
    if imported.status == "RETURNED_TO_S2" or batch.state in {"RETURNED_TO_S2", "CANCELLED", "SUPERSEDED"}:
        return "本批已退回或终止，复核记录已锁定。"
    if batch.workflow_kind == "OBSERVATION" and (batch.state != "REVIEW_OPEN" or batch.quality_ref):
        return "本批观测结果已封存，复核记录已锁定。"
    paused = select(V13Issue.id).where(
        V13Issue.unit_index_id == assignment.unit_index_id, V13Issue.status == "OPEN",
    ).exists()
    if await db.scalar(select(paused)):
        return "材料工单未解决，任务暂停。"
    revision = select(V13Revision.id).where(V13Revision.unit_index_id == assignment.unit_index_id).exists()
    if await db.scalar(select(revision)):
        return "本题已进入金标修订，原复核记录已锁定。"
    if await handoff_locked(db, batch.import_id):
        return "本批已进入交接，复核记录已锁定。"
    return None


async def handoff_locked(db: AsyncSession, import_id: str) -> bool:
    published = select(V13Handoff.id).where(V13Handoff.import_id == import_id).exists()
    exporting = select(Job.id).where(
        Job.kind == "EXPORT_V13", Job.payload["import_id"].as_string() == import_id,
        Job.state.in_(["PENDING", "RUNNING"]),
    ).exists()
    return bool(await db.scalar(select(or_(published, exporting))))


def current_submissions(assignment_ids: Sequence[str]) -> Select[tuple[V13Submission]]:
    return (select(V13Submission).where(V13Submission.assignment_id.in_(assignment_ids))
            .distinct(V13Submission.assignment_id, V13Submission.phase)
            .order_by(V13Submission.assignment_id, V13Submission.phase, V13Submission.version.desc()))


async def assert_frozen_profile(db: AsyncSession, batch: V13Batch,
                                store: ContentStore | None = None) -> None:
    units = list((await db.scalars(select(V13Unit).where(V13Unit.import_id == batch.import_id,
                                             V13Unit.unit_id.in_(batch.selected_ids)))).all())
    dual = batch.sample_ledger.get("algorithm_version") == DUAL_GATE
    versions = (False, True) if dual else (False,)
    if not any(batch.frozen_hash == frozen_hash(units, batch.profile_version, batch.manual_version,
               batch.sample_ledger.get("revision_map"), profile_binding(batch),
               full_dual=dual, v17=old) for old in versions):
        raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "冻结内容或表单定义已变化，须保留原轮并明确升级规则")
    if batch.profile_revision_id:
        profile = await db.get(V13ProfileRevision, batch.profile_revision_id)
        # Retirement only removes future selection. Existing work keeps its signed rules.
        if (profile is None or profile.canonical_hash != batch.profile_hash
                or profile.snapshot_ref != batch.profile_snapshot_ref
                or profile.approval_ref != batch.profile_approval_ref
                or profile.manual_ref != batch.manual_ref or profile.vocabulary_ref != batch.vocabulary_ref):
            raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "原批批准快照引用不一致")
        if store:
            frozen_profile_snapshot(batch, store)


def frozen_profile_snapshot(batch: V13Batch, store: ContentStore) -> dict[str, Any]:
    if not all((batch.profile_snapshot_ref, batch.profile_approval_ref, batch.manual_ref, batch.vocabulary_ref)):
        raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "原批批准快照引用缺失")
    snapshot: dict[str, Any] = store.read_json(batch.profile_snapshot_ref or {})
    # A signed old snapshot cannot silently run against newly deployed core rules.
    # Retirement alone does not change these rules and remains valid for old work.
    try:
        validate_snapshot(batch.dataset, snapshot, legacy=(batch.sample_ledger or {}).get("algorithm_version") != DUAL_GATE,
                          frozen=True)
    except DomainError as exc:
        raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "运行中的核心规则与冻结批准快照不同，须保留原轮并明确升级规则") from exc
    approval = store.read_json(batch.profile_approval_ref or {})
    manual = store.read_json(batch.manual_ref or {})
    vocabulary = store.read_json(batch.vocabulary_ref or {})
    if (canonical_sha256(snapshot) != batch.profile_hash or approval.get("canonical_hash") != batch.profile_hash
            or approval.get("snapshot_ref") != batch.profile_snapshot_ref
            or snapshot.get("version") != batch.profile_version or snapshot.get("manual_version") != batch.manual_version
            or manual != {"version": batch.manual_version, "text": snapshot.get("manual_text")}
            or vocabulary != snapshot.get("vocabulary")):
        raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "冻结配置、批准或手册词表摘要不一致")
    return snapshot


def profile_binding(batch: V13Batch) -> dict[str, Any] | None:
    if not batch.profile_revision_id:
        return None
    return {key: getattr(batch, key) for key in ("profile_revision_id", "profile_hash",
            "profile_snapshot_ref", "profile_approval_ref", "manual_ref", "vocabulary_ref")}


async def approved_profile(db: AsyncSession, profile_id: str, dataset: str,
                           store: ContentStore, *, legacy: bool = False) -> V13ProfileRevision:
    await lock_scope(db, "v13-profile:" + profile_id)
    profile = await db.scalar(select(V13ProfileRevision).where(V13ProfileRevision.id == profile_id).with_for_update())
    if profile is None or profile.dataset != dataset or profile.state != "APPROVED" or not profile.approval_ref:
        raise ApiError(409, "PROFILE_NOT_APPROVED", "新批次或新轮须选择本数据集尚未退休的独立批准配置")
    snapshot = store.read_json(profile.snapshot_ref)
    validate_snapshot(dataset, snapshot, legacy=legacy)
    approval = store.read_json(profile.approval_ref)
    if (canonical_sha256(snapshot) != profile.canonical_hash
            or approval.get("canonical_hash") != profile.canonical_hash
            or approval.get("snapshot_ref") != profile.snapshot_ref
            or approval.get("person_id") in profile.contributor_person_ids
            or approval.get("actor_id") != profile.approver_id
            or not approval.get("signature") or not approval.get("evidence")
            or snapshot["version"] != profile.version or snapshot["manual_version"] != profile.manual_version
            or store.read_json(profile.manual_ref) != {"version": profile.manual_version, "text": snapshot["manual_text"]}
            or store.read_json(profile.vocabulary_ref) != snapshot["vocabulary"]):
        raise ApiError(409, "FROZEN_PROFILE_CONFLICT", "配置批准或手册、词表引用不完整")
    return profile


def bind_profile(profile: V13ProfileRevision) -> dict[str, Any]:
    return {"profile_revision_id": profile.id, "profile_hash": profile.canonical_hash,
            "profile_snapshot_ref": dict(profile.snapshot_ref), "profile_approval_ref": dict(profile.approval_ref or {}),
            "manual_ref": dict(profile.manual_ref), "vocabulary_ref": dict(profile.vocabulary_ref)}


async def review_blocked_family_keys(db: AsyncSession, actor: User) -> set[str]:
    sealed = select(V13Submission.id).where(
        V13Submission.assignment_id == V13Assignment.id, V13Submission.phase == "BLIND",
    ).exists()
    unsealed_families = (await db.scalars(
        select(V13Unit.family_keys)
        .join(V13Assignment, V13Assignment.unit_index_id == V13Unit.id)
        .join(V13Batch, V13Batch.id == V13Assignment.batch_id)
        .where(V13Assignment.user_id == actor.id, V13Assignment.active.is_(True),
               V13Batch.state.notin_(["SUPERSEDED", "CANCELLED", "RETURNED_TO_S2"]), ~sealed)
    )).all()
    if not unsealed_families:
        return set()
    families = list((await db.scalars(select(V13Unit.family_keys))).all())
    return family_scope({key for family in unsealed_families for key in family}, families)


async def assert_review_visible(db: AsyncSession, actor: User, unit: V13Unit) -> None:
    """A related gold read cannot overtake any of this person's active blind work."""
    await lock_scope(db, "v13-person:" + actor.person_id)
    blocked = await review_blocked_family_keys(db, actor)
    if blocked.intersection(unit.family_keys):
        raise ApiError(409, "FAMILY_BLIND_INCOMPLETE", "本人同族独立任务尚未全部封存，不能提前读取草案")


async def require_primary_review(db: AsyncSession, unit: V13Unit) -> V13Assignment:
    imported = await get_import(db, unit.import_id)
    assignment = await db.scalar(select(V13Assignment).join(V13Batch,
        V13Batch.id == V13Assignment.batch_id).where(V13Assignment.unit_index_id == unit.id,
        V13Assignment.active.is_(True),
        (V13Assignment.seat == "A") & (V13Batch.state == "OBSERVED") if imported.full_dual
        else V13Batch.workflow_kind == "VERIFICATION",
        V13Batch.state.notin_(["SUPERSEDED", "CANCELLED", "RETURNED_TO_S2"])))
    if assignment is None:
        raise ApiError(409, "PRIMARY_VERIFICATION_REQUIRED", "修订不能代替本单元主核实人员的独立作答和草案比对")
    phases = set((await db.scalars(select(V13Submission.phase).where(
        V13Submission.assignment_id == assignment.id))).all())
    if phases != {"BLIND", "REVIEW"}:
        raise ApiError(409, "PRIMARY_VERIFICATION_REQUIRED", "本单元须先完成真实主核实两阶段封存")
    return assignment


async def main_release(db: AsyncSession, batch: V13Batch) -> None:
    """Release only already sealed per-person family scopes, never the full N barrier."""
    tasks = (await db.scalars(select(V13Assignment).join(V13Batch, V13Batch.id == V13Assignment.batch_id).where(
        V13Assignment.active.is_(True), V13Batch.state.notin_(["RETURNED_TO_S2", "CANCELLED", "SUPERSEDED"])))).all()
    units = {unit.id: unit for unit in (await db.scalars(select(V13Unit))).all()}
    components = family_components([unit.family_keys for unit in units.values()])
    batch_kinds = {identity: kind for identity, kind in (await db.execute(select(V13Batch.id, V13Batch.workflow_kind).where(V13Batch.id.in_([task.batch_id for task in tasks])))).all()}
    sealed = set((await db.scalars(select(V13Submission.assignment_id).where(
        V13Submission.assignment_id.in_([row.id for row in tasks]), V13Submission.phase == "BLIND"))).all())
    incomplete_groups = {(row.user_id, min(components[units[row.unit_index_id].family_keys[0]]))
                         for row in tasks if row.id not in sealed}
    for row in tasks:
        if batch_kinds[row.batch_id] != "VERIFICATION" or row.phase != "BLIND" or row.id not in sealed:
            continue
        group = (row.user_id, min(components[units[row.unit_index_id].family_keys[0]]))
        if group not in incomplete_groups:
            row.phase, row.status = "REVIEW", "OPEN"
    local_tasks = [task for task in tasks if task.batch_id == batch.id]
    if local_tasks and all(row.phase == "REVIEW" for row in local_tasks):
        batch.state = "VERIFY_OPEN"


def paired_count(assignments: Sequence[V13Assignment], submissions: Sequence[V13Submission]) -> int:
    review = {r.assignment_id for r in submissions if r.phase == "REVIEW"}
    blind = {r.assignment_id for r in submissions if r.phase == "BLIND"}
    seats: dict[str, set[str]] = {}
    for task in assignments:
        if task.active and task.id in review and task.id in blind:
            seats.setdefault(task.unit_index_id, set()).add(task.seat)
    return sum(value == {"A", "B"} for value in seats.values())


async def batch_view(db: AsyncSession, batch: V13Batch, store: ContentStore) -> dict[str, Any]:
    imported = await get_import(db, batch.import_id)
    task_rows = (await db.execute(select(V13Assignment, User.display_name).join(User, User.id == V13Assignment.user_id)
                                   .where(V13Assignment.batch_id == batch.id, V13Assignment.active.is_(True)))).all()
    ids = [row.id for row, _ in task_rows]
    submissions = (await db.scalars(current_submissions(ids))).all()
    total = await db.scalar(select(func.count()).select_from(V13Unit).where(V13Unit.import_id == batch.import_id,
                                                                    V13Unit.dataset == batch.dataset))
    quality = store.read_json(batch.quality_ref) if batch.quality_ref else None
    unit_rows = (await db.scalars(select(V13Unit).where(V13Unit.import_id == batch.import_id,
                                                        V13Unit.unit_id.in_(batch.selected_ids)))).all()
    unit_ids = {unit.id: unit.unit_id for unit in unit_rows}
    passed = await current_verification_records(db, store, unit_rows)
    return {"id": batch.id, "import_id": batch.import_id, "dataset": batch.dataset,
            "workflow_kind": batch.workflow_kind, "state": batch.state, "round": batch.round,
            "tasks_paused_at": batch.tasks_paused_at.isoformat() if batch.tasks_paused_at else None,
            "source_tasks_paused_at": imported.tasks_paused_at.isoformat() if imported.tasks_paused_at else None,
            "N": len(batch.selected_ids) if imported.full_dual else total, "sample_count": len(batch.selected_ids), "selected_ids": batch.selected_ids,
            "sample_ledger": batch.sample_ledger, "profile_version": batch.profile_version,
            "manual_version": batch.manual_version, "frozen_hash": batch.frozen_hash,
            "profile_revision_id": batch.profile_revision_id, "profile_hash": batch.profile_hash,
            "blind_submitted": sum(row.phase == "BLIND" for row in submissions),
            "review_submitted": sum(row.phase == "REVIEW" for row in submissions),
            "verification_completed": len(passed),
            "paired_completed": paired_count([task for task, _ in task_rows], submissions),
            "quality": quality, "parent_id": batch.parent_id,
            "assignments": [{"id": row.id, "unit_index_id": row.unit_index_id,
                             "unit_id": unit_ids.get(row.unit_index_id), "user_id": row.user_id,
                             "assignee_display_name": display_name, "seat": row.seat, "phase": row.phase,
                             "status": row.status} for row, display_name in task_rows]}


async def current_verification_records(db: AsyncSession, store: ContentStore,
                                       units: Sequence[V13Unit]) -> dict[str, V13Verification]:
    """Count only the active primary signatures or revisions anchored to them."""
    ids = [unit.id for unit in units]
    primary_rows = (await db.execute(select(V13Assignment, V13Batch).join(V13Batch,
        V13Batch.id == V13Assignment.batch_id).where(V13Assignment.unit_index_id.in_(ids),
        or_(V13Batch.workflow_kind == "VERIFICATION",
            (V13Assignment.seat == "A") & (V13Batch.state == "OBSERVED")),
        V13Assignment.active.is_(True),
        V13Batch.state.notin_(["SUPERSEDED", "CANCELLED", "RETURNED_TO_S2"])))).all()
    primary = [(task, batch) for task, batch in primary_rows if batch.workflow_kind == "VERIFICATION"
               or batch.sample_ledger.get("algorithm_version") == DUAL_GATE]
    primary_submissions = (await db.scalars(current_submissions([assignment.id for assignment, _ in primary]))).all()
    blind = {row.assignment_id for row in primary_submissions if row.phase == "BLIND"}
    review_versions = {row.assignment_id: row.version for row in primary_submissions if row.phase == "REVIEW"}
    primary_by_unit = {assignment.unit_index_id: assignment.id for assignment, _ in primary
                       if assignment.id in blind and assignment.id in review_versions}
    verified = (await db.scalars(select(V13Verification).where(V13Verification.unit_index_id.in_(ids))
        .order_by(V13Verification.created_at.desc(), V13Verification.id.desc()))).all()
    revisions = {unit.id: unit.final_revision or unit.content_revision for unit in units}
    result = {}
    for record in verified:
        if record.unit_index_id in result or record.verdict != "VERIFIED" or record.content_revision != revisions[record.unit_index_id]:
            continue
        active_id = primary_by_unit.get(record.unit_index_id)
        if not active_id:
            continue
        if record.assignment_id == active_id and record.submission_version == review_versions[active_id]:
            result[record.unit_index_id] = record
        elif record.assignment_id is None and store.read_json(record.record_ref).get("primary_assignment_id") == active_id:
            result[record.unit_index_id] = record
    for blocked_id in await db.scalars(select(V13Issue.unit_index_id).where(
            V13Issue.unit_index_id.in_(ids), V13Issue.status == "OPEN")):
        result.pop(blocked_id, None)
    return result


async def import_report(db: AsyncSession, store: ContentStore, imported: V13Import, *, with_queue: bool = False) -> dict[str, Any]:
    units = list((await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id))).all())
    verified_records = await current_verification_records(db, store, units)
    completed = len(verified_records)
    formal = imported.mode == "formal"
    blockers = [reason for reason in imported.blockers if not formal or reason not in PRE_CHECKLIST_FORMAL_BLOCKERS]
    if completed != len(units):
        blockers.append(f"VERIFICATION_INCOMPLETE:{len(units) - completed}")
    batches = (await db.scalars(select(V13Batch).where(V13Batch.import_id == imported.id))).all()
    observations = [row for row in batches if row.workflow_kind == "OBSERVATION" and row.state not in {"SUPERSEDED", "CANCELLED"}
                    and (not row.parent_id or row.sample_ledger.get("purpose") == "REPLACEMENT")]
    expansions = [row for row in batches if row.workflow_kind == "OBSERVATION" and row.state not in {"SUPERSEDED", "CANCELLED"}
                  and row.parent_id and row.sample_ledger.get("purpose") != "REPLACEMENT"]
    observed_datasets = {row.dataset for row in observations}
    for dataset in sorted({unit.dataset for unit in units} - observed_datasets):
        blockers.append("OBSERVATION_MISSING:" + dataset)
    n = sum(len(row.selected_ids) for row in observations)
    planned_ids = {uid for row in observations for uid in row.selected_ids}
    groups = [{"id": row.id, "dataset": row.dataset, "state": row.state,
               "name": row.sample_ledger.get("group_name", "全量计划"),
               "unit_ids": row.selected_ids} for row in sorted(observations, key=lambda row: row.round)]
    if imported.full_dual and (n != len(units) or expansions
            or planned_ids != {unit.unit_id for unit in units}):
        blockers.append("FULL_DUAL_COVERAGE_INCOMPLETE")
    if imported.full_dual and formal:
        from ..domain.profiles_v13 import SPECIALIZED_HANDOFF_DATASETS

        applicable = {u.dataset for u in units} & SPECIALIZED_HANDOFF_DATASETS

        blockers = [r for r in blockers if r not in {
            "SPECIALIZED_STATISTICS_UNCONFIRMED", "D6_VOCABULARY_UNCONFIRMED",
            "SEC_ATTACK_VOCABULARY_UNCONFIRMED", "SEC_MIA_FORMULA_REVISION_PENDING",
        }]
        for dataset in sorted(applicable):
            active_groups = [b for b in observations if b.dataset == dataset]
            if not active_groups or any(not batch_specialized_approval(b, store) for b in active_groups):
                blockers.append("SPECIALIZED_APPROVAL_REQUIRED:" + dataset)
            if dataset in {"QA-D6", "SEC-D2"} and (
                not active_groups or any(not batch_vocabulary(b, store) for b in active_groups)
            ):
                blockers.append("SPECIALIZED_VOCABULARY_REQUIRED:" + dataset)
    pairs = 0
    m = 0
    quality_summaries = []
    expansion_pairs = 0
    policy = [] if formal else ["EXTERNAL_ALIGNMENT_NOT_CONFIRMED", "POLICY_J1_C1_PENDING"]
    for batch in [*observations, *expansions]:
        is_expansion = batch in expansions
        if batch.sample_ledger.get("shortfall", 0):
            blockers.append("OBSERVATION_SAMPLE_SHORTFALL:" + batch.dataset)
        if batch.quality_ref:
            quality = store.read_json(batch.quality_ref)
            if is_expansion:
                expansion_pairs += int(quality.get("pair_count", 0))
            else:
                pairs += int(quality.get("pair_count", 0))
                m += int(quality.get("m", quality.get("n", 0)))
            quality_summaries.append({"batch_id": batch.id, "dataset": batch.dataset, "quality_ref": batch.quality_ref,
                                      "scope_kind": "EXPANSION" if is_expansion else "INITIAL", **quality})
            if quality.get("action") == "RETURN_TO_S2":
                blockers.append("RETURNED_TO_S2")
            elif quality.get("action") in {"EXPAND_CALIBRATE", "UNDEFINED"}:
                policy.append("QUALITY_POLICY_PENDING:" + batch.dataset)
            if imported.full_dual:
                if (quality.get("algorithm_version") != DUAL_GATE or not (quality["action"] in DUAL_PASS or
                            (quality["action"] == "NOT_APPLICABLE" and quality.get("specialized_handoff")
                             and quality["specialized_handoff"] == batch_specialized_approval(batch, store)
                             and quality["specialized_handoff"]["mode"] == "DOUBLE_REVIEW_ONLY"))
                        or batch.state != "OBSERVED"):
                    blockers.append("FULL_DUAL_" + quality["action"] + ":" + batch.dataset)
            elif formal and (batch.state != "OBSERVED" or quality.get("action") != "NORMAL"
                           or quality.get("algorithm_version") != "cohen-original-points.v13"):
                blockers.append("FORMAL_OBSERVATION_NOT_PASSED:" + batch.dataset)
        else:
            blockers.append(("EXPANSION_INCOMPLETE:" + batch.id) if is_expansion else "OBSERVATION_NOT_CALCULATED:" + batch.dataset)
    if pairs != n:
        blockers.append("OBSERVATION_PAIRS_INCOMPLETE")
    observed_batches = [*observations, *expansions]
    observed_assignments = (await db.scalars(select(V13Assignment).where(
        V13Assignment.batch_id.in_([batch.id for batch in observed_batches]), V13Assignment.active.is_(True)))).all()
    observed_submissions = (await db.scalars(current_submissions([row.id for row in observed_assignments]))).all()
    observed_by_id = {assignment.id: assignment for assignment in observed_assignments}
    observation_counts: dict[tuple[str, str], int] = {}
    for submission in observed_submissions:
        key = (observed_by_id[submission.assignment_id].batch_id, submission.phase)
        observation_counts[key] = observation_counts.get(key, 0) + 1
    paired_completed = paired_count(observed_assignments, observed_submissions)
    if imported.full_dual and paired_completed != len(units):
        blockers.append("FULL_DUAL_SUBMISSIONS_INCOMPLETE")
    sample_plans = [
        {"batch_id": batch.id, "dataset": batch.dataset, "state": batch.state,
         "scope_kind": "EXPANSION" if batch in expansions else "INITIAL",
         "selected_ids": batch.selected_ids, "sample_ledger": batch.sample_ledger,
         "required_count": batch.sample_ledger.get("required_count", len(batch.selected_ids)),
         "actual_count": len(batch.selected_ids), "shortfall": batch.sample_ledger.get("shortfall", 0),
         "blind_submissions": observation_counts.get((batch.id, "BLIND"), 0),
         "review_submissions": observation_counts.get((batch.id, "REVIEW"), 0)}
        for batch in sorted(observed_batches, key=lambda item: item.id)
    ]
    actions = (await db.scalars(select(V13QualityAction).where(V13QualityAction.batch_id.in_(
        [batch.id for batch in observed_batches]), V13QualityAction.kind == "DISAGREEMENT_REVIEW"))).all()
    retained: set[tuple[str, str, str]] = set()
    for action in actions:
        value = store.read_json(action.record_ref)
        evidence = value.get("evidence", {})
        if evidence.get("resolution") == "KEEP_SOURCE":
            retained.add((action.batch_id, evidence.get("unit_index_id", ""), evidence.get("content_revision", "")))
    findings: set[str] = set()
    by_id = {unit.id: unit for unit in units}
    for review in observed_submissions:
        if review.phase != "REVIEW":
            continue
        value = store.read_json(review.payload_ref)
        if value.get("verdict") == "VERIFIED":
            continue
        assignment = observed_by_id[review.assignment_id]
        unit = by_id[assignment.unit_index_id]
        revised = unit.id in verified_records and unit.final_revision and unit.final_revision != assignment.content_revision
        if not revised and (assignment.batch_id, unit.id, assignment.content_revision) not in retained:
            findings.add(unit.id)
    if findings:
        blockers.append(f"OBSERVATION_CONTENT_FINDINGS:{len(findings)}")
    issues = await db.scalar(select(func.count()).select_from(V13Issue).where(V13Issue.import_id == imported.id,
                                                                              V13Issue.status == "OPEN"))
    if issues:
        blockers.append(f"OPEN_MATERIAL_ISSUES:{issues}")
    revisions = (await db.scalars(select(V13Revision).where(V13Revision.unit_index_id.in_([unit.id for unit in units])))).all()
    current_revisions = {unit.id: unit.final_revision or unit.content_revision for unit in units}
    unresolved = sum(row.status == "PENDING" or row.status == "FAIL" and row.source_revision == current_revisions[row.unit_index_id]
                     for row in revisions)
    if unresolved:
        blockers.append(f"UNRESOLVED_REVISIONS:{unresolved}")
    returned = imported.status == "RETURNED_TO_S2" or "RETURNED_TO_S2" in blockers
    if returned:
        blockers.append("RETURNED_TO_S2")
    content_ready = bool(units) and not blockers
    readiness = ("RETURNED_TO_S2" if returned else "WAITING_VERIFICATION" if completed < len(units)
                 else "WAITING_EVIDENCE" if blockers else "WAITING_S3_EVIDENCE_CHECK" if formal else "WAITING_POLICY")
    queue: list[dict[str, Any]] = []
    pair_queue: list[dict[str, Any]] = []
    if with_queue:
        from .gold_decisions import signed_grade_change

        active_batch_ids = [b.id for b in observations if b.state not in {"RETURNED_TO_S2", "CANCELLED"}]
        pair_issues: dict[str, tuple[V13Issue | None, dict[str, Any]]] = {}
        for issue in await db.scalars(select(V13Issue).where(V13Issue.import_id == imported.id)):
            value = store.read_json(issue.record_ref)
            if value.get("pair_case", {}).get("batch_id") in active_batch_ids:
                pair_issues[issue.unit_index_id] = (issue, value)
        for row in await db.scalars(select(V13QualityAction).where(
            V13QualityAction.batch_id.in_(active_batch_ids), V13QualityAction.kind == "PAIR_COMPARED"
        )):
            comparison = store.read_json(row.record_ref)
            uid = comparison["unit_index_id"]
            paired_issue, case = pair_issues.get(uid, (None, {}))
            pair_queue.append({**comparison, "batch_id": row.batch_id,
                "issue_id": paired_issue.id if paired_issue else None, "issue_status": paired_issue.status if paired_issue else None,
                "decision": case.get("decision"), "expert_assigned": bool(case.get("expert_id")),
                "verified": uid in verified_records})
        pending = {r.unit_index_id for r in revisions if r.status == "PENDING"}
        for u in sorted(units, key=lambda u: u.unit_id):
            reasons = []
            if u.id not in verified_records:
                reasons.append("待核实")
            if u.id in findings:
                reasons.append("观测内容分歧")
            if u.id in pending:
                reasons.append("待复验")
            if reasons or u.final_revision:
                queue.append({"unit_id": u.unit_id, "unit_index_id": u.id, "reasons": reasons,
                              "final_revision": u.final_revision})
                decision = signed_grade_change(store, u, verified_records.get(u.id)) if imported.full_dual else None
                queue[-1]["grade_method"] = decision["method"] if decision else None
                queue[-1]["requires_s3"] = bool(u.final_revision and u.id in verified_records and not decision)
    initial_plans = [plan for plan in sample_plans if plan["scope_kind"] == "INITIAL"]
    return {**({"revision_queue": queue, "pair_queue": pair_queue, "groups": groups} if with_queue else {}),
            "import_id": imported.id, "full_dual": imported.full_dual, "paired_completed": paired_completed,
            "N": len(units), "n": n, "m": m, "sample_plans": sample_plans,
            "sample_required": sum(plan["required_count"] for plan in initial_plans),
            "sample_actual": n, "sample_shortfall": sum(plan["shortfall"] for plan in initial_plans),
            "blind_submissions": sum(plan["blind_submissions"] for plan in initial_plans),
            "review_submissions": sum(plan["review_submissions"] for plan in initial_plans),
            "verification_completed": completed, "observation_completed": pairs,
            "expanded_observation_count": sum(len(row.selected_ids) for row in expansions),
            "expanded_observation_completed": expansion_pairs,
            "observation_scope_count": len({identity for batch in observed_batches for identity in batch.selected_ids}),
            "expansions": [{"batch_id": batch.id, "parent_id": batch.parent_id, "state": batch.state,
                             "sample_count": len(batch.selected_ids), "selected_ids": batch.selected_ids,
                             "quality_ref": batch.quality_ref} for batch in expansions],
            "verification_remaining": len(units) - completed, "readiness": readiness,
            "content_ready": content_ready, "demo_ready": content_ready and imported.mode == "demo",
            "blockers": sorted(set(blockers + policy)), "content_blockers": sorted(set(blockers)),
            "policy_blockers": sorted(set(policy)), "quality": quality_summaries,
            "mode": imported.mode, "external_alignment": "ALIGNED" if formal else "NOT_ALIGNED",
            "contract_version": "openkb.s4-s5.v2"}


async def verification_record(db: AsyncSession, store: ContentStore, unit: V13Unit,
                               actor: User, assignment: V13Assignment | None,
                               payload: dict[str, Any], revision: str, *, submission_version: int = 1) -> V13Verification:
    record = {"unit_id": unit.unit_id, "content_revision": revision, "annotator": actor.id,
              "person_id": actor.person_id, "verdict": payload["verdict"],
              "verified_at": now().isoformat(), "review_ref": store.put_json(payload),
              "assignment_id": assignment.id if assignment else None,
              "primary_assignment_id": assignment.id if assignment else payload.get("primary_assignment_id"),
              "review_version": "openkb.s4-review.v3"}
    if "dual_signatures" in payload:
        record["dual_signatures"] = payload["dual_signatures"]
    row = V13Verification(import_id=unit.import_id, unit_index_id=unit.id,
                          assignment_id=assignment.id if assignment else None, actor_id=actor.id,
                          content_revision=revision, verdict=payload["verdict"], record_ref=store.put_json(record),
                          submission_version=submission_version)
    db.add(row)
    return row


async def read_draft(db: AsyncSession, store: ContentStore, assignment_id: str,
                      phase: str) -> dict[str, Any] | None:
    draft = await db.scalar(select(V13Draft).where(V13Draft.assignment_id == assignment_id, V13Draft.phase == phase))
    return {"version": draft.version, "payload": store.read_json(draft.payload_ref)} if draft else None


def frozen_hash(units: list[V13Unit], profile_version: str, manual_version: str,
                revision_map: dict[str, str] | None = None,
                binding: dict[str, Any] | None = None, *, full_dual: bool = False, v17: bool = False) -> str:
    from ..domain.v13 import QUOTAS, SPECIALIZED_FIELDS, V17_TO_BUSINESS, ReviewV3
    rule = {"full_dual_gate": DUAL_GATE, "sec_version": "v1.7" if v17 else "20261116"} if full_dual else {}
    legacy = V17_TO_BUSINESS if v17 else {}
    if binding:
        return canonical_sha256({**rule, "units": sorted((unit.unit_id, (revision_map or {}).get(unit.unit_id, unit.content_revision)) for unit in units),
                                 "profile_version": profile_version, "manual_version": manual_version,
                                 "approved_profile": binding})
    return canonical_sha256({**rule, "units": sorted((unit.unit_id, (revision_map or {}).get(unit.unit_id, unit.content_revision)) for unit in units),
                             "profile_version": profile_version, "manual_version": manual_version,
                             "review_version": "openkb.s4-review.v3", "review_schema": ReviewV3.model_json_schema(),
                             "quotas": {k: QUOTAS[legacy.get(k, k)] for k in QUOTAS},
                             "specialized_fields": {k: SPECIALIZED_FIELDS[legacy.get(k, k)] for k in SPECIALIZED_FIELDS},
                             "profile_state": "LOCAL_BASELINE_PENDING_EXTERNAL_APPROVAL"})


def batch_vocabulary(batch: V13Batch, store: ContentStore) -> dict[str, Any] | None:
    if not batch.vocabulary_ref:
        return None
    value: dict[str, Any] = store.read_json(batch.vocabulary_ref)
    return value if value.get("status") == "APPROVED" else None


def batch_specialized_approval(batch: V13Batch, store: ContentStore) -> dict[str, Any] | None:
    from ..domain.profiles_v13 import specialized_handoff

    if not batch.profile_approval_ref:
        return None
    approval = store.read_json(batch.profile_approval_ref)
    rule = specialized_handoff(batch.dataset, approval)
    if not rule:
        return None
    return {**rule, "profile_hash": batch.profile_hash, "approval_ref": batch.profile_approval_ref}


def accepted_observation(quality: dict[str, Any]) -> bool:
    return quality["action"] in DUAL_PASS or (
        quality["action"] == "NOT_APPLICABLE"
        and (quality.get("specialized_handoff") or {}).get("mode") == "DOUBLE_REVIEW_ONLY"
    )
