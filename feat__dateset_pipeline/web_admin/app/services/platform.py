"""平台管理业务：真实数据库、S5 门禁与隔离审计，不生成演示业务数据。"""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import BizError, ERR_DUPLICATE, ERR_NOT_FOUND, ERR_VALIDATION, err
from app.models.datasets import (
    Dataset,
    DatasetUpdate,
    ProductionBatch,
    QuarantineRecord,
)
from app.schemas import DatasetCreate, ProductionBatchCreate, QuarantineAction, QuarantineCreate
from app.services import pipeline

# validate 拒绝后自动写入隔离仓的操作者标识；与人工登记区分，便于审计与幂等判断。
AUTO_QUARANTINE_OPERATOR = "pipeline:auto"
# 从检查明细文本中提取真实出现的单元编号（如 QA-D2-0001），不虚构、不推测。
UNIT_ID_IN_TEXT = re.compile(r"\b(?:QA|SEC)-D[0-9A-Z]+-\d{4}\b")


def _time(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def batch_view(row: ProductionBatch) -> dict[str, Any]:
    failed = row.status in {"rejected", "failed"}
    return {
        "batch_id": row.batch_id, "dataset_id": row.dataset_code, "status": row.status,
        "validate_status": row.validate_status, "rejected_count": row.rejected_count,
        "unit_count": row.unit_count, "receipt_id": row.receipt_id,
        "checks": row.checks or [], "reasons": row.reasons or [],
        "reconciliation": row.reconciliation, "error_message": row.error_message,
        "can_deliver": row.status == "ready" and row.rejected_count == 0,
        "target_version": ((row.reconciliation or {}).get("delivery") or {}).get("version"),
        "delivery_note": "仅真实 S5 正式签核回执可交付；失败批次必须新建批次" if not failed else "存在拒绝项，禁止交付",
        "operator": row.operator, "created_at": _time(row.created_at),
        "validated_at": _time(row.validated_at), "delivered_at": _time(row.delivered_at),
    }


def quarantine_view(row: QuarantineRecord) -> dict[str, Any]:
    return {
        "quarantine_id": row.quarantine_id, "batch_id": row.batch_id,
        "dataset_id": row.dataset_code, "unit_refs": row.unit_refs,
        "reason": row.reason, "status": row.status, "resolution": row.resolution,
        "operator": row.operator, "created_at": _time(row.created_at), "updated_at": _time(row.updated_at),
    }


async def dashboard(session: AsyncSession) -> dict[str, Any]:
    rows = (await session.execute(select(Dataset).where(Dataset.is_current == 1))).scalars().all()
    batches = (await session.execute(select(ProductionBatch))).scalars().all()
    pending_quarantine = await session.scalar(
        select(func.count()).select_from(QuarantineRecord).where(QuarantineRecord.status == "pending")
    )
    ledger = await asyncio.to_thread(pipeline.readonly_ledger_facts)
    management_counts = {row.dataset_code: row.total_cases for row in rows}
    counts = ledger["counts"] if ledger.get("available") else management_counts
    dimension_counts = {"QA": 0, "SEC": 0}
    track_counts = {"PUBLIC": 0, "PRIVATE": 0}
    for row in rows:
        count = counts.get(row.dataset_code, 0) if ledger.get("available") else row.total_cases
        dimension_counts["SEC" if row.dataset_code.startswith("SEC") else "QA"] += count
        track_counts[row.track] = track_counts.get(row.track, 0) + count
    stages = []
    for name in ("S1", "S2", "S3", "S4", "S5", "S6"):
        if name in {"S3", "S4", "S6"}:
            stages.append({"stage": name, "status": "not_connected", "item_count": None, "pass_rate": None})
            continue
        related = [row for row in batches if row.checks]
        item_count = None
        if related:
            item_count = sum(
                int(check.get("item_count") or 0)
                for row in related for check in row.checks or []
                if str(check.get("stage") or "").lower() == name.lower()
            )
        stages.append({"stage": name, "status": "connected", "item_count": item_count, "pass_rate": None})
    return {
        "source": "official_ledger" if ledger.get("available") else "management_db",
        "source_note": "数量来自正式 S5 台账" if ledger.get("available") else "未配置可用正式台账，当前数量来自管理库，不代表生产基线。本平台不调用 S4 人工标注平台接口。",
        "metrics": {
            "datasets": len(rows), "units": sum(counts.values()),
            "versions": len(ledger.get("versions", [])) if ledger.get("available") else len(rows),
            "batches": len(batches),
        },
        "dimensions": dimension_counts, "tracks": track_counts,
        "pipeline": stages,
        "quality": {
            "validated": sum(row.status in {"ready", "delivered"} for row in batches),
            "rejected": sum(row.rejected_count for row in batches),
            "quarantine_pending": pending_quarantine or 0,
            "items": [batch_view(row) for row in batches if row.status in {"rejected", "failed"}],
        },
        "annotation": {
            "pending": sum(row.pending_cases for row in rows),
            "completed": sum(row.annotated_cases for row in rows),
            "note": "仅展示管理库已有标注计数；不调用 S4 人工标注平台接口，不提供双标席位、仲裁或 IAA 数据。",
        },
        "ledger": {key: value for key, value in ledger.items() if key not in {"history", "versions"}},
    }


async def list_batches(session: AsyncSession, dataset_id: str | None) -> list[dict[str, Any]]:
    query = select(ProductionBatch)
    if dataset_id:
        query = query.where(ProductionBatch.dataset_code == dataset_id)
    rows = (await session.execute(query.order_by(ProductionBatch.created_at.desc()))).scalars().all()
    return [batch_view(row) for row in rows]


async def create_batch(session: AsyncSession, payload: Any, operator: str) -> dict[str, Any]:
    await _dataset(session, payload.dataset_code)
    existing = await session.scalar(select(ProductionBatch).where(ProductionBatch.batch_id == payload.batch_id))
    if existing:
        raise err(ERR_DUPLICATE, "批次已存在；修正必须创建新批次")
    # 路由先验证受控路径，登记只允许后续重复使用该计划与策略。
    await asyncio.to_thread(pipeline.load_request, payload.plan_file, payload.policy_file, payload.batch_id)
    row = ProductionBatch(
        batch_id=payload.batch_id, dataset_code=payload.dataset_code,
        plan_file=payload.plan_file, policy_file=payload.policy_file, operator=operator,
    )
    session.add(row)
    await session.flush()
    return batch_view(row)


async def upload_delivery_package(
    session: AsyncSession, batch_id: str, dataset_code: str, files: dict[str, bytes], operator: str
) -> dict[str, Any]:
    """上传六文件交付包到受控目录；plan/policy 齐全时自动完成批次登记。"""
    await _dataset(session, dataset_code)
    if await session.scalar(select(ProductionBatch).where(ProductionBatch.batch_id == batch_id)):
        raise err(ERR_DUPLICATE, "批次已存在；修正必须创建新批次")
    stored = await asyncio.to_thread(pipeline.save_delivery_package, batch_id, files)
    manifest_dataset = str(stored.get("manifest_dataset") or "")
    if manifest_dataset and manifest_dataset != dataset_code:
        raise err(ERR_VALIDATION, f"manifest.json 声明数据集 {manifest_dataset}，与登记数据集 {dataset_code} 不一致")
    if not (stored.get("plan_ready") and stored.get("policy_ready")):
        return {
            "stored": stored, "registered": False,
            "note": "交付包已写入受控目录；plan.json/policy.json 尚未齐备，请在受控流程补齐后用登记表单完成批次登记",
        }
    payload = ProductionBatchCreate(
        batch_id=batch_id, dataset_code=dataset_code,
        plan_file=str(stored["plan_file"]), policy_file=str(stored["policy_file"]),
    )
    batch = await create_batch(session, payload, operator)
    return {"stored": stored, "registered": True, "batch": batch}


async def _batch(session: AsyncSession, batch_id: str) -> ProductionBatch:
    row = await session.scalar(select(ProductionBatch).where(ProductionBatch.batch_id == batch_id))
    if row is None:
        raise err(ERR_NOT_FOUND, f"批次 {batch_id} 不存在")
    return row


async def validate_batch(session: AsyncSession, batch_id: str) -> dict[str, Any]:
    row = await _batch(session, batch_id)
    if row.status == "delivered":
        raise err(ERR_VALIDATION, "已交付批次冻结，请创建新批次")
    row.status = "validating"
    await session.flush()
    report: dict[str, Any] = {}
    try:
        report = await asyncio.to_thread(pipeline.validate_batch, row.plan_file, row.policy_file, row.batch_id)
        row.checks = report.get("checks", [])
        row.reasons = report.get("reasons", [])
        row.receipt_id = (report.get("receipt") or {}).get("receipt_id")
        row.unit_count = len(report.get("receipt", {}).get("units") or [])
        row.rejected_count = int(report.get("rejected_count") or 0)
        row.validate_status = "passed" if report.get("validated") else "rejected"
        row.status = "ready" if report.get("validated") else "rejected"
    except BizError as error:
        # 只保存业务拒绝说明；底层异常交给统一错误处理器，不泄露 SQL/文件正文。
        row.status = "failed"
        row.validate_status = "failed"
        row.error_message = error.message[:1000]
        row.reasons = [error.message[:1000]]
        row.rejected_count = max(row.rejected_count, 1)
    row.validated_at = datetime.now(UTC)
    quarantined = await _auto_quarantine_rejected(session, row, report)
    await session.flush()
    view = batch_view(row)
    view["auto_quarantined"] = quarantined
    return view


async def _auto_quarantine_rejected(
    session: AsyncSession, row: ProductionBatch, report: dict[str, Any]
) -> int:
    """validate 拒绝后自动写入隔离仓；同批次存在待处理自动记录时幂等跳过。

    记录来源：S5 物理隔离工件审计（quarantine_from_artifacts）优先；
    无工件时按失败检查项汇总（从明细文本提取真实出现的单元编号），
    不解析或虚构明细中不存在的单元。
    """
    if row.rejected_count <= 0 or row.status not in {"rejected", "failed"}:
        return 0
    existing = await session.scalar(
        select(QuarantineRecord).where(
            QuarantineRecord.batch_id == row.batch_id,
            QuarantineRecord.operator == AUTO_QUARANTINE_OPERATOR,
            QuarantineRecord.status == "pending",
        )
    )
    if existing:
        return 0
    created = 0
    artifacts = await asyncio.to_thread(pipeline.quarantine_from_artifacts, row.batch_id)
    for item in artifacts:
        session.add(QuarantineRecord(
            quarantine_id=f"Q-{datetime.now(UTC):%Y%m%d}-{uuid4().hex[:8]}",
            batch_id=row.batch_id, dataset_code=row.dataset_code,
            unit_refs=list(item.get("unit_refs") or []),
            reason=f"自动隔离（S5 工件）：{item.get('reason')} · 文件 {item.get('file_count', 0)} 份",
            operator=AUTO_QUARANTINE_OPERATOR,
        ))
        created += 1
    if not artifacts:
        failures = [
            check for check in (report.get("checks") or row.checks or [])
            if str(check.get("status")) in {"failed", "missing", "unimplemented"}
        ]
        detail_text = "；".join(
            f"{check.get('layer')}:{str(check.get('detail'))[:120]}" for check in failures[:5]
        ) or str(row.error_message or (row.reasons or ["validate 拒绝"])[0])[:400]
        unit_refs: list[str] = []
        for check in failures:
            for found in UNIT_ID_IN_TEXT.findall(f"{check.get('detail') or ''} {check.get('basis') or ''}"):
                if found not in unit_refs:
                    unit_refs.append(found)
        session.add(QuarantineRecord(
            quarantine_id=f"Q-{datetime.now(UTC):%Y%m%d}-{uuid4().hex[:8]}",
            batch_id=row.batch_id, dataset_code=row.dataset_code,
            unit_refs=unit_refs[:500],
            reason=f"validate 拒绝 {row.rejected_count} 项，自动隔离待处理：{detail_text}",
            operator=AUTO_QUARANTINE_OPERATOR,
        ))
        created += 1
    await session.flush()
    return created


async def deliver_batch(session: AsyncSession, batch_id: str) -> dict[str, Any]:
    row = await _batch(session, batch_id)
    if row.status == "delivered":
        raise err(ERR_VALIDATION, "批次已交付并冻结，不能重复交付")
    if row.status != "ready" or row.rejected_count != 0 or not row.receipt_id:
        raise err(ERR_VALIDATION, "批次未通过 validate 或存在拒绝项，禁止交付")
    result = await asyncio.to_thread(
        pipeline.formal_delivery, row.plan_file, row.policy_file, row.batch_id, row.receipt_id
    )
    if result.get("state") != "submitted":
        raise err(ERR_VALIDATION, "S5 尚未形成正式入账事实")
    row.status = "delivered"
    row.delivered_at = datetime.now(UTC)
    row.reconciliation = {"delivery": result}
    await session.flush()
    return batch_view(row)


async def list_quarantine(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (await session.execute(select(QuarantineRecord).order_by(QuarantineRecord.created_at.desc()))).scalars().all()
    return [quarantine_view(row) for row in rows]


async def create_quarantine(session: AsyncSession, payload: QuarantineCreate, operator: str) -> dict[str, Any]:
    await _dataset(session, payload.dataset_code)
    row = QuarantineRecord(
        quarantine_id=f"Q-{datetime.now(UTC):%Y%m%d}-{uuid4().hex[:8]}",
        batch_id=payload.batch_id, dataset_code=payload.dataset_code,
        unit_refs=payload.unit_refs, reason=payload.reason, operator=operator,
    )
    session.add(row)
    await session.flush()
    return quarantine_view(row)


async def handle_quarantine(session: AsyncSession, quarantine_id: str, payload: QuarantineAction, operator: str) -> dict[str, Any]:
    row = await session.scalar(select(QuarantineRecord).where(QuarantineRecord.quarantine_id == quarantine_id))
    if row is None:
        raise err(ERR_NOT_FOUND, "隔离项不存在")
    if row.status != "pending":
        raise err(ERR_VALIDATION, "隔离项已处理，不能重复操作")
    if payload.action == "rebatch":
        if not payload.new_batch_id or payload.new_batch_id == row.batch_id:
            raise err(ERR_VALIDATION, "修复后必须填写不同于原批次的新批次编号")
        if await session.scalar(select(ProductionBatch).where(ProductionBatch.batch_id == payload.new_batch_id)):
            raise err(ERR_DUPLICATE, "新批次编号已存在")
        row.status = "rebatch_required"
        row.resolution = {"action": "rebatch", "new_batch_id": payload.new_batch_id, "reason": payload.reason, "operator": operator, "note": "仅登记重入要求；新批次需登记受控计划并重新 validate"}
    else:
        row.status = "retired"
        row.resolution = {"action": "retire", "reason": payload.reason, "operator": operator, "note": "隔离记录废弃，不删除已交付版本或篡改台账"}
    row.operator = operator
    await session.flush()
    await session.refresh(row)
    return quarantine_view(row)


async def reconcile_batch(session: AsyncSession, batch_id: str, reference: dict[str, Any], quotas: dict[str, int], plan: dict[str, int]) -> dict[str, Any]:
    row = await _batch(session, batch_id)
    _, _, reconcile = await asyncio.to_thread(pipeline.pipeline_modules)
    plan_data = pipeline.read_json(pipeline.controlled_file(row.plan_file, pipeline.get_settings().pipeline_root, "批次计划"))
    directory_path = pipeline.controlled_subdirectory(pipeline.get_settings().pipeline_root, str(plan_data.get("delivery_dir") or f"deliveries/{batch_id}"), "交付目录")
    allowed_reference = {key: value for key, value in reference.items() if key in reconcile.Reference.__dataclass_fields__ and key != "receipts"}
    ref = reconcile.Reference(**allowed_reference)
    ledger = pipeline.ReadOnlyReconciliationLedger()
    ref.receipt_rows = ledger.receipt_rows
    result = await asyncio.to_thread(reconcile.reconcile, directory_path, reference=ref, quotas=quotas or None, plan=plan or None, ledger=ledger)
    row.reconciliation = pipeline.clean(result.as_dict())
    await session.flush()
    return row.reconciliation


async def _dataset(session: AsyncSession, dataset_code: str) -> Dataset:
    row = await session.scalar(select(Dataset).where(Dataset.dataset_code == dataset_code, Dataset.is_current == 1))
    if row is None:
        raise err(ERR_NOT_FOUND, "数据集不存在")
    return row


async def create_dataset(session: AsyncSession, payload: DatasetCreate, operator: str) -> dict[str, Any]:
    if await session.scalar(select(Dataset).where(Dataset.dataset_code == payload.dataset_code)):
        raise err(ERR_DUPLICATE, "数据集编号已存在")
    row = Dataset(**payload.model_dump())
    session.add(row)
    await session.flush()
    return {"dataset_id": row.dataset_code, "version": row.version, "status": "draft"}


async def update_dataset(session: AsyncSession, dataset_id: str, name: str, operator: str) -> dict[str, Any]:
    row = await _dataset(session, dataset_id)
    if row.version_locked:
        raise err(ERR_VALIDATION, "当前版本已冻结，请发布新版本")
    previous = row.name
    row.name = name
    session.add(DatasetUpdate(dataset_id=row.id, field="name", old_value=previous, new_value=name, operator=operator))
    await session.flush()
    return {"dataset_id": row.dataset_code, "name": row.name, "version": row.version}
