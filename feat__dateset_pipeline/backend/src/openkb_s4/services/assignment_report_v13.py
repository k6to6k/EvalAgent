"""On-demand report of the assignment plan and sealed progress."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User, now
from ..models_v13 import V13Assignment, V13Batch, V13Import, V13Issue, V13Submission, V13Unit
from .content_store import ContentStore
from .workflow_v13 import current_verification_records

REPORT_TIMEZONE = timezone(timedelta(hours=8))
BATCH_STATES = {
    "BLIND_OPEN": "独立判断开放",
    "REVIEW_OPEN": "复核开放",
    "VERIFY_OPEN": "核实进行中",
    "VERIFICATION_SEALED": "全轮复核已封存",
    "OBSERVED": "观测已封存",
    "RETURNED_TO_S2": "已退回 S2",
    "CANCELLED": "已取消",
    "SUPERSEDED": "已替换",
}


@dataclass(frozen=True)
class WorkRow:
    assignment: V13Assignment
    unit_id: str
    display_name: str
    username: str
    blind_at: datetime | None
    review_at: datetime | None
    paused: bool


def timestamp(value: datetime | None) -> str:
    return value.astimezone(REPORT_TIMEZONE).isoformat(sep=" ", timespec="seconds") if value else "—"


def literal(value: str) -> str:
    return re.sub(r'([|\\`*_\[\]])', lambda match: f"&#{ord(match[0])};",
                  escape(" ".join(value.splitlines()), quote=False))


def work_status(row: WorkRow, batch_state: str) -> str:
    if row.review_at is not None:
        return "复核已封存"
    if row.assignment.status == "CANCELLED" or batch_state == "CANCELLED":
        return "已取消"
    if batch_state in {"RETURNED_TO_S2", "SUPERSEDED"}:
        return "已终止"
    if not row.assignment.active:
        return "已补派"
    if row.paused:
        return "材料工单暂停"
    if row.assignment.phase == "REVIEW":
        return "待复核"
    if row.blind_at is not None:
        return "独立已封存，待开放复核"
    return "待独立判断"


def assignment_table(rows: list[WorkRow], batch_state: str) -> list[str]:
    lines = [
        "| 题号 | 席位 | 人员 | 账号 | 分派时间 | 独立封存时间 | 最近复核封存时间 | 作业状态 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        assignment = row.assignment
        seat = "主核实" if assignment.seat == "V" else assignment.seat
        cells = (literal(row.unit_id), literal(seat), literal(row.display_name), literal(row.username),
                 timestamp(assignment.created_at), timestamp(row.blind_at), timestamp(row.review_at),
                 work_status(row, batch_state))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


async def assignment_report(db: AsyncSession, store: ContentStore, batch: V13Batch,
                            imported: V13Import) -> str:
    seals = (select(
        V13Submission.assignment_id,
        func.min(V13Submission.created_at).filter(V13Submission.phase == "BLIND").label("blind_at"),
        func.max(V13Submission.created_at).filter(V13Submission.phase == "REVIEW").label("review_at"),
    ).join(V13Assignment, V13Assignment.id == V13Submission.assignment_id)
        .where(V13Assignment.batch_id == batch.id).group_by(V13Submission.assignment_id).subquery())
    paused = select(V13Issue.id).where(
        V13Issue.unit_index_id == V13Unit.id, V13Issue.status == "OPEN",
    ).exists()
    query = (select(V13Assignment, V13Unit.unit_id, User.display_name, User.username,
                    seals.c.blind_at, seals.c.review_at, paused)
             .join(V13Unit, V13Unit.id == V13Assignment.unit_index_id)
             .join(User, User.id == V13Assignment.user_id)
             .outerjoin(seals, seals.c.assignment_id == V13Assignment.id)
             .where(V13Assignment.batch_id == batch.id)
             .order_by(V13Unit.unit_id, V13Assignment.seat, V13Assignment.created_at.desc(), V13Assignment.id))
    all_rows = [WorkRow(*row) for row in (await db.execute(query)).all()]
    active = [row for row in all_rows if row.assignment.active]
    archived = not active and batch.state in {"SUPERSEDED", "CANCELLED"}
    if archived:
        last_seat: dict[tuple[str, str], WorkRow] = {}
        for row in all_rows:
            last_seat.setdefault((row.unit_id, row.assignment.seat), row)
        active = list(last_seat.values())

    observation = batch.workflow_kind == "OBSERVATION"
    expected_seats = {"A", "B"} if observation else {"V"}
    completed: dict[str, set[str]] = defaultdict(set)
    by_user: dict[str, list[WorkRow]] = defaultdict(list)
    for row in active:
        by_user[row.username].append(row)
        if row.review_at is not None:
            completed[row.unit_id].add(row.assignment.seat)
    total = len(batch.selected_ids)
    done_ids = {unit_id for unit_id in batch.selected_ids if expected_seats <= completed[unit_id]}
    done = len(done_ids)
    status = "RETURNED_TO_S2" if imported.status == "RETURNED_TO_S2" else batch.state
    lines = [
        "# S4 分派进度报告", "",
        f"- 来源批次：{literal(imported.batch_id)}",
        f"- 来源版本：{literal(imported.source_revision)}",
        f"- 数据集：{literal(batch.dataset)}",
        f"- 计划类型：{'全量双人标注' if imported.full_dual else '双人观测' if observation else '全量核实'} · 第 {batch.round} 轮",
        f"- 计划编号：{batch.id}",
        f"- 计划状态：{literal(BATCH_STATES.get(status, status))}",
        f"- 分派发布时间：{timestamp(batch.created_at)}",
        f"- 报告生成时间：{timestamp(now())}（UTC+08:00）",
    ]
    if archived:
        lines.append("- 汇总范围：归档轮次最后一份席位分派")
    lines.extend(["", "## 完成情况", "",
                  f"- 复核已封存题目 {done}/{total}，待封存 {total - done} 题",
                  f"- 独立已封存席位 {sum(row.blind_at is not None for row in active)}/{len(active)}",
                  f"- 复核已封存席位 {sum(row.review_at is not None for row in active)}/{len(active)}"])
    if (imported.full_dual or not observation) and not archived:
        # A seal arriving after the seat query belongs to the next download.
        units = (await db.scalars(select(V13Unit).where(V13Unit.import_id == imported.id,
                                  V13Unit.unit_id.in_(done_ids)))).all()
        verified = await current_verification_records(db, store, units)
        lines.append(f"- 全量核实通过 {len(verified)}/{total}（按最终修订核实结论计）")

    lines.extend(["", "## 人员进度", "",
                  "| 人员 | 账号 | 分派席位 | 独立已封存 | 复核已封存 |",
                  "| --- | --- | --- | --- | --- |"])
    for username, rows in sorted(by_user.items()):
        blind_count = sum(row.blind_at is not None for row in rows)
        review_count = sum(row.review_at is not None for row in rows)
        lines.append(f"| {literal(rows[0].display_name)} | {literal(username)} | {len(rows)} | {blind_count} | {review_count} |")
    lines.extend(["", "## 逐题分派明细", "", *assignment_table(active, status)])
    active_ids = {row.assignment.id for row in active}
    history = [row for row in all_rows if row.assignment.id not in active_ids]
    if history:
        lines.extend(["", "## 历史分派", "", *assignment_table(history, status)])
    return "\n".join(lines) + "\n"
