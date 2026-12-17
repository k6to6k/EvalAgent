"""数据集域服务：查询、写操作、版本发布与导出的业务逻辑。

路由保持薄，复杂逻辑（统计重算、乐观锁、四道校验编排、版本三校验）落在此层，
对齐《接口设计说明书》§7.5–§7.8、评测集规范 §3.6 与
《数据集接口改造设计（对齐 EvalAgent v3.0）v1.0》。
"""
from __future__ import annotations

import logging

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import (
    ERR_DUPLICATE,
    ERR_FORBIDDEN,
    ERR_NOT_FOUND,
    ERR_PUBLIC_TRACK_LOCKED,
    ERR_VALIDATION,
    err,
)
from app.models.datasets import Corpus, Dataset, DatasetAnnotation, DatasetCase, DatasetChangelog
from app.schemas import (
    AnnotationSubmit,
    BatchAnnotateItem,
    CaseCreate,
    CaseUpdate,
    VersionPublishRequest,
)
from app.services import versioning
from app.services.dataset_specs import spec_for
from app.services.case_schemas import (
    ACCESS_BOUNDARY,
    CASE_SCHEMA_FIELDS,
    SAMPLING_CONSTRAINTS,
    SCHEMA_PROVISIONED,
    schema_ref_for,
)
from app.services.fingerprint import normalize_question, question_digest

GROUP_LABELS = {
    "retrieval_qa": "检索与回答",
    "security": "安全攻防",
    "quality": "知识质量",
}
PUBLIC_LOCKED_REASON = "官方轨固定不动 · 变更需发新版本"

# ---- 金标访问边界（改造设计 v1.0 §3.4；F2：骨架期基于 X-Role 透传，统一认证接入后对齐）----
GOLD_VISIBLE_ROLES = {"admin", "operator"}
_access_log = logging.getLogger("openkb.access")


def gold_visible(role: str) -> bool:
    """该角色是否可见金标原始内容。"""
    return role in GOLD_VISIBLE_ROLES


def audit_gold_access(role: str, endpoint: str, dataset_id: str, request_id: str) -> None:
    """越权访问金标审计日志：只记元信息，绝不记录金标内容。"""
    _access_log.warning(
        "gold access denied | role=%s endpoint=%s dataset_id=%s request_id=%s",
        role, endpoint, dataset_id, request_id,
    )


# ---------------------------------------------------------------- 初始化
async def init_db() -> None:
    """按 ORM 元数据建表（开发/测试期；正式走 Alembic）。"""
    from app.db.session import create_all
    from app.models.datasets import Base

    await create_all(Base.metadata)


# ---------------------------------------------------------------- 查询
async def list_groups(session: AsyncSession) -> list[dict]:
    """#22 数据集清单：按 group_name 分组聚合当前版本。"""
    rows = (
        await session.execute(
            select(Dataset).where(Dataset.is_current == 1).order_by(Dataset.dataset_code)
        )
    ).scalars().all()

    groups: dict[str, dict] = {}
    for ds in rows:
        g = groups.setdefault(
            ds.group_name,
            {
                "group": ds.group_name,
                "name": GROUP_LABELS.get(ds.group_name, ds.group_name),
                "dataset_count": 0,
                "case_count": 0,
                "items": [],
            },
        )
        g["dataset_count"] += 1
        g["case_count"] += ds.total_cases
        g["items"].append(
            {
                "dataset_id": ds.dataset_code,
                "name": ds.name,
                "track": ds.track,
                "version": ds.version,
                "version_locked": bool(ds.version_locked),
                "case_schema_ref": schema_ref_for(ds.group_name),
                "total": ds.total_cases,
                "annotated": ds.annotated_cases,
                "pending_annotation": ds.pending_cases,
                "source": ds.source_datasets,
                **spec_for(ds.dataset_code),
            }
        )
    # 固定分组顺序，缺组补空壳，保证前端三组卡片稳定渲染
    ordered = []
    for key in ("retrieval_qa", "security", "quality"):
        ordered.append(groups.get(key, {"group": key, "name": GROUP_LABELS[key], "dataset_count": 0, "case_count": 0, "items": []}))
    return ordered


async def get_current_dataset(session: AsyncSession, dataset_id: str) -> Dataset:
    ds = (
        await session.execute(
            select(Dataset).where(Dataset.dataset_code == dataset_id, Dataset.is_current == 1)
        )
    ).scalar_one_or_none()
    if ds is None:
        raise err(ERR_NOT_FOUND, f"数据集 {dataset_id} 不存在")
    return ds


async def get_dataset_detail(session: AsyncSession, dataset_id: str) -> dict:
    """#23 数据集详情：版本、轨、进度、防漏、批次、关联语料。"""
    ds = await get_current_dataset(session, dataset_id)
    corpora = (
        await session.execute(
            select(Corpus).where(Corpus.usage_status == "used").order_by(Corpus.corpus_code)
        )
    ).scalars().all()
    return {
        "dataset_id": ds.dataset_code,
        "name": ds.name,
        "track": ds.track,
        "version": ds.version,
        "version_locked_reason": PUBLIC_LOCKED_REASON if ds.track == "PUBLIC" else None,
        "total": ds.total_cases,
        "annotated": ds.annotated_cases,
        "pending_annotation": ds.pending_cases,
        "leak_check_hits": ds.leak_check_hits,
        "source": ds.source_datasets,
        **spec_for(ds.dataset_code),
        "batch": ds.batch_label,
        "metric_codes": [],
        # 改造设计 v1.0 §3.2：目录元数据四要素（Schema 引用/字段约束/采样约束/访问边界）
        "case_schema_ref": schema_ref_for(ds.group_name),
        "case_schema_provisioned": SCHEMA_PROVISIONED,
        "case_schema_fields": list(CASE_SCHEMA_FIELDS),
        "sampling_constraints": dict(SAMPLING_CONSTRAINTS),
        "access_boundary": dict(ACCESS_BOUNDARY),
        "corpora": [
            {
                "corpus_id": c.corpus_code,
                "name": c.name,
                "doc_count": c.doc_count,
                "kind": c.kind,
                "usage": c.usage_status,
                "produced_questions": 0,
            }
            for c in corpora
        ],
    }


async def get_stats(session: AsyncSession, dataset_id: str) -> dict:
    """#24 标注进度指标。"""
    ds = await get_current_dataset(session, dataset_id)
    total = ds.total_cases
    annotated = ds.annotated_cases
    rate = round(annotated / total, 4) if total else 0.0
    return {
        "total": total,
        "annotated": annotated,
        "pending_annotation": ds.pending_cases,
        "leak_check_hits": ds.leak_check_hits,
        "deleted": ds.deleted_cases,
        "annotation_rate": rate,
    }


async def catalog(session: AsyncSession, group: str | None, track: str | None) -> list[dict]:
    """#40 Agent 只读目录（改造设计 v1.0 §3.3，dataset.list 的物理载体）。

    硬边界：永不返回题目原文、gold、标注记录、语料文件路径。
    """
    cond = [Dataset.is_current == 1]
    if group:
        cond.append(Dataset.group_name == group)
    if track:
        cond.append(Dataset.track == track)
    rows = (
        await session.execute(
            select(Dataset).where(*cond).order_by(Dataset.dataset_code)
        )
    ).scalars().all()

    return [
        {
            "dataset_id": ds.dataset_code,
            "version": ds.version,
            "name": ds.name,
            "track": ds.track,
            "group": ds.group_name,
            "version_locked": bool(ds.version_locked),
            "case_schema_ref": schema_ref_for(ds.group_name),
            "case_schema_provisioned": SCHEMA_PROVISIONED,
            "case_schema_fields": list(CASE_SCHEMA_FIELDS),
            "sampling_constraints": dict(SAMPLING_CONSTRAINTS),
            "access_boundary": dict(ACCESS_BOUNDARY),
            "case_count": ds.total_cases,
        }
        for ds in rows
    ]


async def list_cases(
    session: AsyncSession,
    dataset_id: str,
    *,
    status: str | None,
    difficulty: str | None,
    corpus_id: str | None,
    keyword: str | None,
    limit: int,
    offset: int,
) -> tuple[list[dict], int]:
    """#25 题目列表（筛选 + 分页）。"""
    ds = await get_current_dataset(session, dataset_id)
    cond = [DatasetCase.dataset_id == ds.id]
    if status:
        cond.append(DatasetCase.status == status)
    if difficulty:
        cond.append(DatasetCase.difficulty == difficulty)
    if keyword:
        cond.append(DatasetCase.case_code.contains(keyword))

    corpus_map: dict[int, str] = {}
    if corpus_id:
        corpus = (
            await session.execute(select(Corpus).where(Corpus.corpus_code == corpus_id))
        ).scalar_one_or_none()
        if corpus is not None:
            cond.append(DatasetCase.source_corpus_id == corpus.id)
            corpus_map[corpus.id] = corpus.name

    total = (
        await session.execute(select(func.count()).select_from(DatasetCase).where(*cond))
    ).scalar_one()
    rows = (
        await session.execute(
            select(DatasetCase)
            .where(*cond)
            .order_by(DatasetCase.case_code)
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    # 补语料名
    cids = {r.source_corpus_id for r in rows if r.source_corpus_id}
    if cids:
        cs = (
            await session.execute(select(Corpus).where(Corpus.id.in_(cids)))
        ).scalars().all()
        corpus_map.update({c.id: c.name for c in cs})

    items = []
    for r in rows:
        items.append(
            {
                "case_id": r.case_code,
                "question": r.question_preview,
                "difficulty": r.difficulty,
                "status": r.status,
                "corpus": (
                    {"corpus_id": corpus_id, "name": corpus_map.get(r.source_corpus_id)}
                    if r.source_corpus_id
                    else None
                ),
                "gold_count": r.gold_count,
                "source": r.case_source,
                "doc_ids": list(r.gold_doc_keys or []),
                "relevance_grades": list(r.relevance_grades or []),
                "scenario": r.scenario,
                "annotated_at": r.updated_at.isoformat() if r.status == "stored" else None,
            }
        )
    return items, total


async def get_case(
    session: AsyncSession,
    dataset_id: str,
    case_id: str,
    role: str = "operator",
    request_id: str = "",
) -> dict:
    """#26 单题详情：gold、标注记录、变更流水。

    改造设计 v1.0 §3.4：无金标权限角色（viewer/agent）gold 与标注 notes 置空。
    """
    ds = await get_current_dataset(session, dataset_id)
    case = await _get_case_row(session, ds.id, case_id)
    annotation = (
        await session.execute(
            select(DatasetAnnotation)
            .where(DatasetAnnotation.case_id == case.id)
            .order_by(DatasetAnnotation.annotated_at.desc())
            .limit(1)
        )
    ).scalars().first()
    changelog = (
        await session.execute(
            select(DatasetChangelog)
            .where(DatasetChangelog.dataset_id == ds.id)
            .order_by(DatasetChangelog.created_at.desc())
            .limit(20)
        )
    ).scalars().all()

    gold = []
    if case.gold_doc_keys and case.relevance_grades:
        for doc_key, grade in zip(case.gold_doc_keys, case.relevance_grades, strict=False):
            gold.append({"doc_key": doc_key, "grade": grade})

    # 金标访问边界：无权限角色字段置空并留审计痕（不回错误，保证目录性字段可用）
    visible = gold_visible(role)
    if not visible:
        audit_gold_access(role, "GET /datasets/{id}/cases/{case_id}", ds.dataset_code, request_id)
        gold = []

    return {
        "case_id": case.case_code,
        "dataset_id": ds.dataset_code,
        "version": ds.version,
        "question": case.question_preview,
        "paraphrases": [],
        "difficulty": case.difficulty,
        "scenario": case.scenario,
        "source": case.case_source,
        "status": case.status,
        "gold": gold,
        "annotation": (
            {
                "status": "stored" if case.status == "stored" else case.status,
                "annotator": annotation.annotator if annotation else None,
                "annotated_at": annotation.annotated_at.isoformat() if annotation else None,
                "notes": (annotation.payload or {}).get("notes") if (annotation and visible) else None,
            }
        ),
        "changelog": [
            {
                "version": cl.to_version,
                "op": cl.change_type,
                "at": cl.created_at.isoformat(),
            }
            for cl in changelog
        ],
    }


async def get_changelog(session: AsyncSession, dataset_id: str) -> list[dict]:
    """#32 变更记录（版本流水）。"""
    ds = await get_current_dataset(session, dataset_id)
    rows = (
        await session.execute(
            select(DatasetChangelog)
            .where(DatasetChangelog.dataset_id == ds.id)
            .order_by(DatasetChangelog.created_at.desc())
        )
    ).scalars().all()
    return [
        {
            "version": cl.to_version,
            "type": cl.change_type,
            "date": cl.created_at.date().isoformat(),
            "added": cl.added,
            "retired": cl.retired,
            "revised": cl.revised,
            "reason": cl.reason,
            "approver": cl.approver,
            "operator": cl.operator,
            "swap_ratio": cl.swap_ratio,
        }
        for cl in rows
    ]


# ---------------------------------------------------------------- 写操作
async def _get_case_row(session: AsyncSession, dataset_id: int, case_id: str) -> DatasetCase:
    case = (
        await session.execute(
            select(DatasetCase).where(
                DatasetCase.dataset_id == dataset_id, DatasetCase.case_code == case_id
            )
        )
    ).scalar_one_or_none()
    if case is None:
        raise err(ERR_NOT_FOUND, f"题目 {case_id} 不存在")
    return case


async def _next_case_code(session: AsyncSession, dataset_id: int, prefix: str) -> str:
    n = (
        await session.execute(
            select(func.count()).select_from(DatasetCase).where(DatasetCase.dataset_id == dataset_id)
        )
    ).scalar_one()
    return f"{prefix}-{n + 1:04d}"


async def _recount(session: AsyncSession, ds: Dataset) -> None:
    """按题目实际状态重算数据集进度计数。"""
    total = (
        await session.execute(
            select(func.count())
            .select_from(DatasetCase)
            .where(DatasetCase.dataset_id == ds.id, DatasetCase.status != "deleted")
        )
    ).scalar_one()
    annotated = (
        await session.execute(
            select(func.count())
            .select_from(DatasetCase)
            .where(DatasetCase.dataset_id == ds.id, DatasetCase.status == "stored")
        )
    ).scalar_one()
    deleted = (
        await session.execute(
            select(func.count())
            .select_from(DatasetCase)
            .where(DatasetCase.dataset_id == ds.id, DatasetCase.status == "deleted")
        )
    ).scalar_one()
    ds.total_cases = total
    ds.annotated_cases = annotated
    ds.pending_cases = total - annotated
    ds.deleted_cases = deleted


async def create_case(session: AsyncSession, dataset_id: str, payload: CaseCreate) -> dict:
    """#27 新增题目。PUBLIC 轨禁止新增（2031）。"""
    ds = await get_current_dataset(session, dataset_id)
    if ds.track == "PUBLIC":
        raise err(ERR_PUBLIC_TRACK_LOCKED, "官方轨不可新增题目 · 变更需发新版本")

    digest = question_digest(payload.question)
    dup = (
        await session.execute(
            select(DatasetCase).where(
                DatasetCase.dataset_id == ds.id, DatasetCase.question_digest == digest
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise err(ERR_DUPLICATE, f"题目指纹重复：{dup.case_code}")

    prefix = ds.dataset_code.replace("QA-", "QAD").replace("SEC-", "SEC")
    case_code = await _next_case_code(session, ds.id, prefix)
    case = DatasetCase(
        dataset_id=ds.id,
        case_code=case_code,
        question_digest=digest,
        question_preview=normalize_question(payload.question),
        gold_count=len(payload.gold),
        gold_doc_keys=[g.doc_key for g in payload.gold],
        relevance_grades=[g.grade for g in payload.gold],
        difficulty=payload.difficulty.value if payload.difficulty else None,
        scenario=payload.scenario,
        answerable=payload.answerable.value,
        case_source=payload.source,
        status="pending",
    )
    session.add(case)
    await session.flush()
    await _recount(session, ds)
    return {"case_id": case.case_code, "status": case.status}


async def update_case(
    session: AsyncSession, dataset_id: str, case_id: str, payload: CaseUpdate
) -> dict:
    """#28 修订题目（乐观锁 version）。PUBLIC 轨已入库题禁止修订（2031）。"""
    ds = await get_current_dataset(session, dataset_id)
    case = await _get_case_row(session, ds.id, case_id)

    if ds.track == "PUBLIC" and case.status == "stored":
        raise err(ERR_PUBLIC_TRACK_LOCKED, "官方轨已入库题目不可原地修订 · 变更需发新版本")

    # 乐观锁
    if payload.version is not None and case.annotation_version not in (None, payload.version):
        raise err(ERR_DUPLICATE, "乐观锁冲突：题目已被他人修订，请刷新后重试")

    if payload.question is not None:
        case.question_digest = question_digest(payload.question)
        case.question_preview = normalize_question(payload.question)
    if payload.difficulty is not None:
        case.difficulty = payload.difficulty.value
    if payload.scenario is not None:
        case.scenario = payload.scenario
    if payload.answerable is not None:
        case.answerable = payload.answerable.value
    if payload.gold is not None:
        case.gold_count = len(payload.gold)
        case.gold_doc_keys = [g.doc_key for g in payload.gold]
        case.relevance_grades = [g.grade for g in payload.gold]

    case.annotation_version = payload.version or case.annotation_version or "v1"
    await session.flush()
    return {"case_id": case.case_code, "status": case.status, "version": case.annotation_version}


async def retire_case(session: AsyncSession, dataset_id: str, case_id: str) -> dict:
    """#29 退役题目（软删 status=deleted）。"""
    ds = await get_current_dataset(session, dataset_id)
    case = await _get_case_row(session, ds.id, case_id)
    case.status = "deleted"
    await session.flush()
    await _recount(session, ds)
    return {"case_id": case.case_code, "status": "deleted"}


async def _apply_annotation(
    session: AsyncSession, ds: Dataset, case: DatasetCase, ann: AnnotationSubmit, annotator: str
) -> dict:
    """单题四道校验 + 落标注。任一失败整题退回，返回失败项。"""
    from app.services.admission import admit_case

    admission = admit_case(
        {
            "question": case.question_preview,
            "gold": [{"doc_key": g.doc_key, "grade": g.grade} for g in ann.gold],
        }
    )
    annotation = DatasetAnnotation(
        case_id=case.id,
        annotation_type="gold",
        payload={
            "gold": [{"doc_key": g.doc_key, "grade": g.grade, "span": g.span} for g in ann.gold],
            "answerable": ann.answerable.value,
            "difficulty": ann.difficulty.value if ann.difficulty else None,
            "notes": ann.notes,
        },
        result="stored" if admission.ok else "rejected",
        reject_reason="; ".join(f"{f.stage}: {f.reason}" for f in admission.failures) or None,
        annotator=annotator,
    )
    session.add(annotation)

    if admission.ok:
        case.status = "stored"
        case.gold_count = len(ann.gold)
        case.gold_doc_keys = [g.doc_key for g in ann.gold]
        case.relevance_grades = [g.grade for g in ann.gold]
        if ann.difficulty is not None:
            case.difficulty = ann.difficulty.value
        case.answerable = ann.answerable.value
        case.annotation_version = (case.annotation_version or "v0")
    await session.flush()
    return {
        "case_id": case.case_code,
        "ok": admission.ok,
        "failures": [{"stage": f.stage, "reason": f.reason} for f in admission.failures],
    }


async def annotate_case(
    session: AsyncSession, dataset_id: str, case_id: str, ann: AnnotationSubmit, annotator: str
) -> dict:
    """#30 提交人工标注核实。"""
    ds = await get_current_dataset(session, dataset_id)
    case = await _get_case_row(session, ds.id, case_id)
    result = await _apply_annotation(session, ds, case, ann, annotator)
    if result["ok"]:
        await _recount(session, ds)
    return result


async def batch_annotate(
    session: AsyncSession, dataset_id: str, items: list[BatchAnnotateItem], annotator: str
) -> dict:
    """#31 批量标注（≤上限/次；任一条防漏命中则整批拒绝）。"""
    ds = await get_current_dataset(session, dataset_id)
    limit = get_settings().batch_annotate_limit
    if len(items) > limit:
        raise err(ERR_VALIDATION, f"批量标注单次上限 {limit} 条，当前 {len(items)} 条")

    results = []
    all_ok = True
    for item in items:
        case = await _get_case_row(session, ds.id, item.case_id)
        r = await _apply_annotation(session, ds, case, item.annotation, annotator)
        results.append(r)
        if not r["ok"]:
            all_ok = False

    if all_ok:
        await _recount(session, ds)
    return {"all_ok": all_ok, "results": results}


# ---------------------------------------------------------------- 版本与导出
async def publish_version(
    session: AsyncSession, dataset_id: str, req: VersionPublishRequest, operator: str
) -> dict:
    """#33 发布新版本：三校验 + 新版本行 + 变更流水。"""
    ds = await get_current_dataset(session, dataset_id)
    added = len(req.cases_add)
    retired = len(req.cases_retire)
    # 换血比例以「退役」相对存量计；纯新增（扩容）不视为换血
    base = ds.total_cases or 1
    swap_ratio = round(retired / base, 4) if ds.total_cases else 0.0

    versioning.validate_release(
        track=ds.track,
        change_type=req.change_type.value,
        swap_ratio=swap_ratio,
        swap_ratio_cap=get_settings().swap_ratio_monthly_cap,
        has_double_approval=req.has_double_approval,
    )

    new_version = versioning.next_version(ds.version, req.change_type.value)

    # 旧版本降为历史
    await session.execute(
        update(Dataset).where(Dataset.id == ds.id).values(is_current=0)
    )
    new_ds = Dataset(
        dataset_code=ds.dataset_code,
        version=new_version,
        name=ds.name,
        dimension=ds.dimension,
        track=ds.track,
        group_name=ds.group_name,
        total_cases=ds.total_cases + added - retired,
        annotated_cases=ds.annotated_cases,
        pending_cases=max(ds.pending_cases + added - retired, 0),
        leak_check_hits=ds.leak_check_hits,
        deleted_cases=ds.deleted_cases,
        batch_label=ds.batch_label,
        version_locked=1 if ds.track == "PUBLIC" else 0,
        license=ds.license,
        is_current=1,
        source_datasets=ds.source_datasets,
    )
    session.add(new_ds)
    await session.flush()
    # 变更流水同时挂到旧行与新行，保证当前版本查询可见
    for target_id in (ds.id, new_ds.id):
        session.add(
            DatasetChangelog(
                dataset_id=target_id,
                from_version=ds.version,
                to_version=new_version,
                change_type=req.change_type.value,
                added=added,
                retired=retired,
                revised=len(req.cases_revise),
                swap_ratio=swap_ratio,
                reason=req.reason,
                approver=req.approver,
                operator=operator,
            )
        )
    await session.flush()
    return {"dataset_id": ds.dataset_code, "version": new_version, "swap_ratio": swap_ratio}


async def export_dataset(
    session: AsyncSession, dataset_id: str, include_deleted: bool, role: str = "operator", request_id: str = ""
) -> dict:
    """#34 导出数据集（六文件批次交付包结构）。

    改造设计 v1.0 §3.4：无金标权限角色整单拒绝（403/1004）。
    """
    ds = await get_current_dataset(session, dataset_id)
    if not gold_visible(role):
        audit_gold_access(role, "POST /datasets/{id}/export", ds.dataset_code, request_id)
        raise err(ERR_FORBIDDEN, "无权限导出含金标的数据集")
    cond = [DatasetCase.dataset_id == ds.id]
    if not include_deleted:
        cond.append(DatasetCase.status != "deleted")
    rows = (
        await session.execute(select(DatasetCase).where(*cond).order_by(DatasetCase.case_code))
    ).scalars().all()

    questions = [
        {"case_id": r.case_code, "dataset": ds.dataset_code, "question": r.question_preview,
         "difficulty": r.difficulty, "scenario": r.scenario, "answerable": r.answerable}
        for r in rows
    ]
    gold = [
        {
            "case_id": r.case_code,
            "gold_doc_ids": r.gold_doc_keys or [],
            "relevance_grades": r.relevance_grades or [],
        }
        for r in rows
    ]
    return {
        "dataset_id": ds.dataset_code,
        "version": ds.version,
        "track": ds.track,
        "exported_cases": len(rows),
        "files": {
            "questions.jsonl": questions,
            "gold.jsonl": gold,
            "metadata.json": {
                "dataset_code": ds.dataset_code,
                "version": ds.version,
                "track": ds.track,
                "license": ds.license,
                "batch": ds.batch_label,
                "exported_at": ds.updated_at.isoformat(),
            },
        },
    }


# ---------------------------------------------------------------- 语料
async def list_corpora(
    session: AsyncSession, *, kind: str | None, limit: int, offset: int
) -> tuple[list[dict], int]:
    """#35 语料列表。"""
    cond = []
    if kind:
        cond.append(Corpus.kind == kind)
    total = (await session.execute(select(func.count()).select_from(Corpus).where(*cond))).scalar_one()
    rows = (
        await session.execute(
            select(Corpus).where(*cond).order_by(Corpus.corpus_code).limit(limit).offset(offset)
        )
    ).scalars().all()
    items = [
        {
            "corpus_id": c.corpus_code,
            "name": c.name,
            "kind": c.kind,
            "doc_count": c.doc_count,
            "usage": c.usage_status,
            "created_at": c.created_at.date().isoformat() if c.created_at else None,
            "produced_questions": 0,
            "produced_dataset": None,
        }
        for c in rows
    ]
    return items, total


async def create_corpus(session: AsyncSession, payload, operator: str) -> dict:
    """#36 添加语料。"""
    n = (await session.execute(select(func.count()).select_from(Corpus))).scalar_one()
    corpus = Corpus(
        corpus_code=f"COR-{n + 1:03d}",
        name=payload.name,
        kind=payload.kind.value,
        doc_count=payload.doc_count,
        usage_status="unused",
        license=payload.license,
        commercial_ok=1 if payload.commercial_ok else 0,
        origin=payload.origin,
        file_path=payload.file_path,
        operator=operator,
    )
    session.add(corpus)
    await session.flush()
    return {"corpus_id": corpus.corpus_code, "kind": corpus.kind}


async def delete_corpus(session: AsyncSession, corpus_id: str) -> dict:
    """#37 删除语料。"""
    corpus = (
        await session.execute(select(Corpus).where(Corpus.corpus_code == corpus_id))
    ).scalar_one_or_none()
    if corpus is None:
        raise err(ERR_NOT_FOUND, f"语料 {corpus_id} 不存在")
    await session.execute(sa_delete(Corpus).where(Corpus.id == corpus.id))
    return {"corpus_id": corpus_id, "deleted": True}


async def corpus_produced(session: AsyncSession, corpus_id: str) -> dict:
    """#39 该语料产出的题目统计。"""
    corpus = (
        await session.execute(select(Corpus).where(Corpus.corpus_code == corpus_id))
    ).scalar_one_or_none()
    if corpus is None:
        raise err(ERR_NOT_FOUND, f"语料 {corpus_id} 不存在")
    n = (
        await session.execute(
            select(func.count())
            .select_from(DatasetCase)
            .where(DatasetCase.source_corpus_id == corpus.id, DatasetCase.status != "deleted")
        )
    ).scalar_one()
    return {"corpus_id": corpus_id, "produced_questions": n}
