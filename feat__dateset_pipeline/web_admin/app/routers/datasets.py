"""数据集路由（《接口设计说明书》4.3 / 第 7 章，#22–#34、#40；改造设计 v1.0）。

薄路由层：解析入参 → 调服务层 → 包络返回。业务规则在 services/datasets.py。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.envelope import ok, page
from app.schemas import (
    AnnotationSubmit,
    BatchAnnotateRequest,
    CaseCreate,
    CaseUpdate,
    ExportRequest,
    VersionPublishRequest,
)
from app.services import datasets as svc

router = APIRouter(prefix="/datasets", tags=["datasets"])


@router.get("")
async def list_datasets(request: Request, session: AsyncSession = Depends(get_session)):
    """#22 数据集清单（按分组：检索与回答/安全攻防/知识质量）★ P0。"""
    groups = await svc.list_groups(session)
    return ok({"groups": groups}, request.state.request_id)


@router.get("/catalog")
async def dataset_catalog(
    request: Request,
    group: str | None = None,
    track: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    """#40 Agent 只读目录（dataset.list 物理载体；字段白名单，不含题目与金标）P1a。"""
    items = await svc.catalog(session, group=group, track=track)
    return ok({"items": items}, request.state.request_id)


@router.get("/{dataset_id}")
async def get_dataset(
    dataset_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#23 数据集详情（版本、轨、标注进度、防漏）★ P1a。"""
    data = await svc.get_dataset_detail(session, dataset_id)
    return ok(data, request.state.request_id)


@router.get("/{dataset_id}/stats")
async def get_dataset_stats(
    dataset_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#24 数据集统计（总数/已标注/待标/防漏命中）★ P1a。"""
    data = await svc.get_stats(session, dataset_id)
    return ok(data, request.state.request_id)


@router.get("/{dataset_id}/cases")
async def list_cases(
    dataset_id: str,
    request: Request,
    status: str | None = None,
    difficulty: str | None = None,
    corpus_id: str | None = None,
    batch: str | None = None,
    keyword: str | None = None,
    limit: int = 20,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    """#25 题目列表（状态/难度/语料/批次筛选 + 分页）★ P1a。"""
    items, total = await svc.list_cases(
        session,
        dataset_id,
        status=status,
        difficulty=difficulty,
        corpus_id=corpus_id,
        keyword=keyword,
        limit=min(limit, 200),
        offset=offset,
    )
    return page(items, total, limit, offset, request.state.request_id)


@router.get("/{dataset_id}/cases/{case_id}")
async def get_case(
    dataset_id: str, case_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#26 单题详情（问题、难度、gold、标注记录）★ P1a；viewer/agent 角色金标置空。"""
    data = await svc.get_case(
        session, dataset_id, case_id, role=request.state.role, request_id=request.state.request_id
    )
    return ok(data, request.state.request_id)


@router.post("/{dataset_id}/cases")
async def create_case(
    dataset_id: str,
    payload: CaseCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#27 新增题目（PUBLIC 轨禁止新增→2031）P1b。"""
    data = await svc.create_case(session, dataset_id, payload)
    return ok(data, request.state.request_id)


@router.patch("/{dataset_id}/cases/{case_id}")
async def update_case(
    dataset_id: str,
    case_id: str,
    payload: CaseUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#28 修订题目（乐观锁 version；已入库题修订须升 major）P1b。"""
    data = await svc.update_case(session, dataset_id, case_id, payload)
    return ok(data, request.state.request_id)


@router.delete("/{dataset_id}/cases/{case_id}")
async def retire_case(
    dataset_id: str, case_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#29 退役题目（软删 status=deleted）P1b。"""
    data = await svc.retire_case(session, dataset_id, case_id)
    return ok(data, request.state.request_id)


@router.post("/{dataset_id}/cases/{case_id}/annotate")
async def annotate_case(
    dataset_id: str,
    case_id: str,
    payload: AnnotationSubmit,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#30 提交人工标注核实（防泄漏零命中才可入库）P1b。"""
    data = await svc.annotate_case(session, dataset_id, case_id, payload, request.state.role)
    return ok(data, request.state.request_id)


@router.post("/{dataset_id}/cases/batch-annotate")
async def batch_annotate(
    dataset_id: str,
    payload: BatchAnnotateRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#31 批量提交标注（≤200 条/次；任一条防漏命中整批拒绝）P1b。"""
    data = await svc.batch_annotate(session, dataset_id, payload.items, request.state.role)
    return ok(data, request.state.request_id)


@router.get("/{dataset_id}/changelog")
async def get_changelog(
    dataset_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#32 变更记录（版本流水）★ P1a。"""
    items = await svc.get_changelog(session, dataset_id)
    return ok({"items": items}, request.state.request_id)


@router.post("/{dataset_id}/versions")
async def publish_version(
    dataset_id: str,
    payload: VersionPublishRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#33 发布新版本（含换血；三校验 2031/2033/2034）P1c。"""
    data = await svc.publish_version(session, dataset_id, payload, request.state.role)
    return ok(data, request.state.request_id)


@router.post("/{dataset_id}/export")
async def export_dataset(
    dataset_id: str,
    payload: ExportRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#34 导出数据集 P1c；无金标权限角色整单拒绝（403/1004）。"""
    data = await svc.export_dataset(
        session, dataset_id, payload.include_deleted,
        role=request.state.role, request_id=request.state.request_id,
    )
    return ok(data, request.state.request_id)
