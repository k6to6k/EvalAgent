"""语料路由（《接口设计说明书》4.3 / §7.9，#35–#39）。

薄路由层：解析入参 → 调服务层 → 包络返回。业务规则在 services/datasets.py。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.envelope import ok, page
from app.schemas import CorpusCreate, ExtractQuestionsRequest
from app.services import datasets as svc
from app.services.extract_job import ExtractJob, ExtractJobStatus

router = APIRouter(prefix="/corpora", tags=["corpora"])


@router.get("")
async def list_corpora(
    request: Request,
    kind: str | None = None,
    limit: int = 20,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    """#35 语料列表（类型/使用状态）★ P0。"""
    items, total = await svc.list_corpora(session, kind=kind, limit=min(limit, 200), offset=offset)
    return page(items, total, limit, offset, request.state.request_id)


@router.post("")
async def create_corpus(
    payload: CorpusCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#36 添加语料 P1c。"""
    data = await svc.create_corpus(session, payload, request.state.role)
    return ok(data, request.state.request_id)


@router.delete("/{corpus_id}")
async def delete_corpus(
    corpus_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#37 删除语料 P1c。"""
    data = await svc.delete_corpus(session, corpus_id)
    return ok(data, request.state.request_id)


@router.post("/{corpus_id}/extract-questions")
async def extract_questions(
    corpus_id: str,
    payload: ExtractQuestionsRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """#38 从语料提取题目（202 异步 job；轨匹配 2035/冻结 2036/样本不足 2037）P1c。"""
    from app.errors import ERR_CORPUS_TOO_SMALL, ERR_DATASET_FROZEN, ERR_TRACK_MISMATCH, err

    # 校验语料存在
    await svc.corpus_produced(session, corpus_id)
    # 校验目标数据集存在
    ds = await svc.get_current_dataset(session, payload.target_dataset_id)

    # 2035 轨匹配：public 语料只能出 PUBLIC 轨题，business 只能出 PRIVATE
    from app.models.datasets import Corpus
    from sqlalchemy import select

    corpus = (
        await session.execute(select(Corpus).where(Corpus.corpus_code == corpus_id))
    ).scalar_one()
    if (corpus.kind == "public" and ds.track != "PUBLIC") or (
        corpus.kind == "business" and ds.track != "PRIVATE"
    ):
        raise err(ERR_TRACK_MISMATCH, "语料轨与目标数据集轨不匹配")

    # 2036 目标数据集版本已冻结（官方轨固定）
    if ds.version_locked == 1:
        raise err(ERR_DATASET_FROZEN)

    # 2037 样本不足
    if corpus.doc_count < 10:
        raise err(ERR_CORPUS_TOO_SMALL, f"语料文档数 {corpus.doc_count} < 10")

    # 骨架阶段：登记任务快照并直接返回 queued（真实管线由 S1/S2 接入后驱动）
    job = ExtractJob(
        job_id=f"JOB-EX-{hash((corpus_id, payload.target_dataset_id)) % 10000:04d}",
        corpus_id=corpus_id,
        target_dataset_id=payload.target_dataset_id,
        count=payload.count,
        strategy=payload.strategy,
        status=ExtractJobStatus.queued,
        pipeline=["种子采样", "LLM 生成", "反向验证", "人工核实"],
        created_at=__import__("datetime").datetime.now(),
        updated_at=__import__("datetime").datetime.now(),
    )
    return ok(
        {
            "job_id": job.job_id,
            "status": job.status.value,
            "pipeline": job.pipeline,
        },
        request.state.request_id,
    )


@router.get("/{corpus_id}/produced")
async def corpus_produced(
    corpus_id: str, request: Request, session: AsyncSession = Depends(get_session)
):
    """#39 该语料产出的题目统计 P1c。"""
    data = await svc.corpus_produced(session, corpus_id)
    return ok(data, request.state.request_id)
