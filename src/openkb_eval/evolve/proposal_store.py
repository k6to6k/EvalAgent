"""提案、来源快照及追加式生命周期事件的存储。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import RLock
from typing import Protocol

from pydantic import BaseModel, Field

from openkb_eval.agent_core.models import ChangeProposal, EvidenceRef, ProposalStatus, RollbackStatus
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.risk_policy import evaluate as evaluate_risk, snapshot as risk_snapshot


class ProposalSubmission(BaseModel):
    """经 Evolution 校验的提案，包含来源和证据定位。"""

    run_id: str = Field(min_length=1)
    round: int = Field(ge=1, strict=True)
    target_id: str = Field(min_length=1)
    recipe_id: str = Field(min_length=1)
    is_mock: bool
    proposal: ChangeProposal
    evidence: tuple[EvidenceRef, ...]


@dataclass(frozen=True)
class ProposalLifecycleEvent:
    event_ref: str
    proposal_ref: str
    occurred_at: datetime
    event_type: str = "QUEUED_FOR_APPROVAL"
    actor: str = "EvalAgent"
    prior_status: str = "PENDING"
    resulting_status: str = "PENDING"
    detail: dict[str, object] | None = None


@dataclass(frozen=True)
class ProposalRecord:
    proposal_ref: str
    submission: ProposalSubmission
    event: ProposalLifecycleEvent
    later_events: tuple[ProposalLifecycleEvent, ...] = ()
    # 入队时冻结的风险判定（声明/最终风险、命中规则、策略版本、审批人数）；
    # 持久化存储回读时填充，内存记录可为 None（此时按当前策略计算）。
    risk_snapshot: dict[str, object] | None = None

    @property
    def history(self) -> tuple[ProposalLifecycleEvent, ...]:
        return (self.event, *self.later_events)

    @property
    def status(self) -> ProposalStatus:
        latest = self.later_events[-1] if self.later_events else self.event
        return ProposalStatus(latest.resulting_status)

    @property
    def standard_status(self) -> str:
        """标准库 ``change_request.status`` 口径（PENDING 按审批进度拆分）。"""
        if self.status is ProposalStatus.PENDING:
            approved = sum(
                1 for event in self.history
                if event.event_type == "APPROVAL" and (event.detail or {}).get("decision") == "APPROVE"
            )
            return "partially_approved" if approved else "pending"
        return {
            ProposalStatus.APPROVED: "approved",
            ProposalStatus.REJECTED: "rejected",
            ProposalStatus.DEFERRED: "DEFERRED",
            ProposalStatus.APPLIED: "APPLIED",
            ProposalStatus.VERIFYING: "VERIFYING",
            ProposalStatus.CONFIRMED: "CONFIRMED",
            ProposalStatus.EXPIRED: "EXPIRED",
        }.get(self.status, self.status.value)

    @property
    def rollback_status(self) -> RollbackStatus:
        for event in reversed(self.later_events):
            if event.event_type == "ROLLBACK" and event.detail is not None:
                return RollbackStatus(event.detail["rollback_status"])
        return self.submission.proposal.rollback_status

    @property
    def proposal(self) -> ChangeProposal:
        return self.submission.proposal.model_copy(
            deep=True,
            update={
                "status": self.status,
                "rollback_status": self.rollback_status,
                "lifecycle_event_refs": [event.event_ref for event in self.history],
            },
        )


@dataclass(frozen=True)
class ProposalEnqueueResult:
    """同来源键且内容不同返回空 record，其他结果携带实际已入队的记录。"""

    record: ProposalRecord | None
    created: bool = False


@dataclass(frozen=True)
class ProposalEventResult:
    record: ProposalRecord
    event: ProposalLifecycleEvent
    created: bool


@dataclass(frozen=True)
class EvolutionArchive:
    archive_ref: str
    record: ProposalRecord
    verdict: ProposalLifecycleEvent


class ProposalPersistenceError(RuntimeError):
    """提案事务未能完成。错误消息可进入普通运行日志。"""


class ProposalStore(Protocol):
    @property
    def durable(self) -> bool: ...

    def enqueue(self, submissions: Sequence[ProposalSubmission]) -> list[ProposalEnqueueResult]:
        """原子写入可接受的提案和事件，返回与输入顺序相同的结果。"""
        ...

    def get(self, proposal_ref: str) -> ProposalRecord | None: ...

    def get_event(self, event_ref: str) -> ProposalLifecycleEvent | None: ...


def _prepare(submission: ProposalSubmission) -> tuple[str, str]:
    key = json.dumps(
        [submission.run_id, submission.round, submission.proposal.proposal_id],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    proposal_ref = "proposal:" + sha256(key.encode("ascii")).hexdigest()
    # 比较实际提交的业务内容及证据定位。入队时间和事件 ID 由存储生成。
    payload = json.dumps(
        submission.model_dump(mode="json"),
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return proposal_ref, payload


def _queue_event(proposal_ref: str) -> ProposalLifecycleEvent:
    return ProposalLifecycleEvent(
        event_ref=proposal_ref.replace("proposal:", "proposal-event:", 1),
        proposal_ref=proposal_ref,
        occurred_at=utcnow(),
    )


def _record(payload: str, event: ProposalLifecycleEvent) -> ProposalRecord:
    return ProposalRecord(event.proposal_ref, ProposalSubmission.model_validate_json(payload), event)


class InMemoryProposalStore:
    """用于 Mock 运行。记录按值存储，回读不共享可变的提案对象。"""

    durable = False

    def __init__(self) -> None:
        self._rows: dict[str, tuple[str, ProposalLifecycleEvent]] = {}
        self._events: dict[str, ProposalLifecycleEvent] = {}
        self._lock = RLock()

    def enqueue(self, submissions: Sequence[ProposalSubmission]) -> list[ProposalEnqueueResult]:
        requests = [_prepare(submission) for submission in submissions]
        results: list[ProposalEnqueueResult] = []
        added: dict[str, tuple[str, ProposalLifecycleEvent]] = {}
        with self._lock:
            for proposal_ref, payload in requests:
                previous = self._rows.get(proposal_ref) or added.get(proposal_ref)
                if previous is not None:
                    stored_payload, event = previous
                    record = _record(stored_payload, event) if stored_payload == payload else None
                    results.append(ProposalEnqueueResult(record))
                else:
                    event = _queue_event(proposal_ref)
                    results.append(ProposalEnqueueResult(_record(payload, event), created=True))
                    added[proposal_ref] = payload, event
            self._rows.update(added)
            self._events.update((event.event_ref, event) for _, event in added.values())
        return results

    def get(self, proposal_ref: str) -> ProposalRecord | None:
        with self._lock:
            row = self._rows.get(proposal_ref)
            return _record(*row) if row is not None else None

    def get_event(self, event_ref: str) -> ProposalLifecycleEvent | None:
        with self._lock:
            return self._events.get(event_ref)


class SqliteProposalStore:
    """SQLite 事务保存提案和审计事件，提交顺序用于推导当前状态。"""

    _DDL = """
    BEGIN IMMEDIATE;
    CREATE TABLE IF NOT EXISTS change_proposal (
        proposal_ref TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        round INTEGER NOT NULL CHECK (round >= 1),
        proposal_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (run_id, round, proposal_id)
    );
    CREATE TABLE IF NOT EXISTS proposal_lifecycle_event (
        event_ref TEXT PRIMARY KEY,
        proposal_ref TEXT NOT NULL REFERENCES change_proposal(proposal_ref),
        occurred_at TEXT NOT NULL,
        event_type TEXT NOT NULL,
        actor TEXT NOT NULL,
        prior_status TEXT NOT NULL,
        resulting_status TEXT NOT NULL,
        sequence INTEGER NOT NULL DEFAULT 0,
        detail_json TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS proposal_single_queue_event
        ON proposal_lifecycle_event (proposal_ref) WHERE event_type = 'QUEUED_FOR_APPROVAL';
    CREATE TABLE IF NOT EXISTS evolution_archive (
        archive_ref TEXT PRIMARY KEY,
        proposal_ref TEXT NOT NULL UNIQUE REFERENCES change_proposal(proposal_ref),
        decision_event_ref TEXT NOT NULL UNIQUE REFERENCES proposal_lifecycle_event(event_ref)
    );
    CREATE TABLE IF NOT EXISTS proposal_risk_snapshot (
        proposal_ref TEXT PRIMARY KEY REFERENCES change_proposal(proposal_ref),
        decision_json TEXT NOT NULL
    );
    """

    _EVENT_COLUMNS = (
        "event_ref, proposal_ref, occurred_at, event_type, actor, "
        "prior_status, resulting_status, detail_json"
    )

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = RLock()
        try:
            self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            try:
                self._conn.execute("PRAGMA foreign_keys = ON")
                with self._conn:
                    self._conn.executescript(self._DDL)
                    self._upgrade_event_schema()
            except sqlite3.Error:
                self._conn.close()
                raise
        except sqlite3.Error as exc:
            raise ProposalPersistenceError("无法初始化提案存储") from exc

    @property
    def durable(self) -> bool:
        return self.path not in ("", ":memory:")

    def _upgrade_event_schema(self) -> None:
        # 第一批的库每张提案只有一条入队事件，迁移后它的顺序为 0。
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(proposal_lifecycle_event)")}
        if "sequence" not in columns:
            self._conn.execute(
                "ALTER TABLE proposal_lifecycle_event ADD COLUMN sequence INTEGER NOT NULL DEFAULT 0"
            )
        if "detail_json" not in columns:
            self._conn.execute("ALTER TABLE proposal_lifecycle_event ADD COLUMN detail_json TEXT")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS proposal_event_order "
            "ON proposal_lifecycle_event (proposal_ref, sequence)"
        )

    def _insert_event(self, event: ProposalLifecycleEvent, sequence: int) -> None:
        detail = (
            json.dumps(event.detail, ensure_ascii=True, allow_nan=False)
            if event.detail is not None else None
        )
        self._conn.execute(
            "INSERT INTO proposal_lifecycle_event (event_ref, proposal_ref, occurred_at, "
            "event_type, actor, prior_status, resulting_status, sequence, detail_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event.event_ref, event.proposal_ref, event.occurred_at.isoformat(),
             event.event_type, event.actor, event.prior_status, event.resulting_status,
             sequence, detail),
        )

    def enqueue(self, submissions: Sequence[ProposalSubmission]) -> list[ProposalEnqueueResult]:
        requests = [(submission, *_prepare(submission)) for submission in submissions]
        results: list[ProposalEnqueueResult] = []
        try:
            with self._lock, self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                for submission, proposal_ref, payload in requests:
                    row = self._conn.execute(
                        "SELECT payload FROM change_proposal WHERE proposal_ref = ?", (proposal_ref,)
                    ).fetchone()
                    if row is not None:
                        record = self._read_record(proposal_ref, row[0]) if row[0] == payload else None
                        results.append(ProposalEnqueueResult(record))
                        continue

                    event = _queue_event(proposal_ref)
                    self._conn.execute(
                        "INSERT INTO change_proposal "
                        "(proposal_ref, run_id, round, proposal_id, payload) VALUES (?, ?, ?, ?, ?)",
                        (proposal_ref, submission.run_id, submission.round,
                         submission.proposal.proposal_id, payload),
                    )
                    self._insert_event(event, sequence=0)
                    frozen = risk_snapshot(evaluate_risk(submission.proposal))
                    self._conn.execute(
                        "INSERT INTO proposal_risk_snapshot (proposal_ref, decision_json) "
                        "VALUES (?, ?)",
                        (
                            proposal_ref,
                            json.dumps(frozen, ensure_ascii=True, allow_nan=False, sort_keys=True),
                        ),
                    )
                    results.append(ProposalEnqueueResult(
                        replace(_record(payload, event), risk_snapshot=frozen), created=True,
                    ))
        except sqlite3.Error as exc:
            raise ProposalPersistenceError("提案及入队事件写入失败") from exc
        return results

    @staticmethod
    def _decode_event(row: tuple) -> ProposalLifecycleEvent:
        event_ref, proposal_ref, occurred_at, event_type, actor, prior, resulting, detail = row
        return ProposalLifecycleEvent(
            event_ref, proposal_ref, datetime.fromisoformat(occurred_at),
            event_type, actor, prior, resulting, json.loads(detail) if detail is not None else None,
        )

    def _read_record(self, proposal_ref: str, payload: str) -> ProposalRecord:
        rows = self._conn.execute(
            f"SELECT {self._EVENT_COLUMNS} FROM proposal_lifecycle_event "
            "WHERE proposal_ref = ? ORDER BY sequence",
            (proposal_ref,),
        )
        history = tuple(self._decode_event(row) for row in rows)
        if not history or history[0].event_type != "QUEUED_FOR_APPROVAL":
            raise ProposalPersistenceError("提案缺少入队事件")
        row = self._conn.execute(
            "SELECT decision_json FROM proposal_risk_snapshot WHERE proposal_ref = ?",
            (proposal_ref,),
        ).fetchone()
        frozen = json.loads(row[0]) if row is not None else None
        return replace(_record(payload, history[0]), later_events=history[1:], risk_snapshot=frozen)

    def get(self, proposal_ref: str) -> ProposalRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM change_proposal WHERE proposal_ref = ?", (proposal_ref,)
            ).fetchone()
            return self._read_record(proposal_ref, row[0]) if row is not None else None

    def get_event(self, event_ref: str) -> ProposalLifecycleEvent | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {self._EVENT_COLUMNS} FROM proposal_lifecycle_event WHERE event_ref = ?",
                (event_ref,),
            ).fetchone()
        return self._decode_event(row) if row is not None else None

    def list_for_run(self, run_id: str) -> tuple[ProposalRecord, ...]:
        """按已保存的来源运行、轮次及提案标识回读。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT proposal_ref, payload FROM change_proposal "
                "WHERE run_id = ? ORDER BY round, proposal_id",
                (run_id,),
            ).fetchall()
            records = tuple(self._read_record(ref, payload) for ref, payload in rows)
        if any(record.submission.run_id != run_id for record in records):
            raise ProposalPersistenceError("提案载荷与来源运行不一致")
        return records

    def list_all(self) -> tuple[ProposalRecord, ...]:
        """按稳定顺序（proposal_ref）回读全部提案，供管理端列表与分页。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT proposal_ref, payload FROM change_proposal ORDER BY proposal_ref",
            ).fetchall()
            return tuple(self._read_record(ref, payload) for ref, payload in rows)

    def get_archive(self, proposal_ref: str) -> EvolutionArchive | None:
        """按提案读取最终判定及完整审计链。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT archive_ref, decision_event_ref FROM evolution_archive WHERE proposal_ref = ?",
                (proposal_ref,),
            ).fetchone()
            if row is None:
                return None
            record = self.get(proposal_ref)
            if record is None:
                raise ProposalPersistenceError("档案缺少来源提案")
            archive_ref, decision_ref = row
            verdict = next((event for event in record.history if event.event_ref == decision_ref), None)
            if verdict is None:
                raise ProposalPersistenceError("档案缺少最终判定事件")
            return EvolutionArchive(archive_ref, record, verdict)

    def _append_lifecycle_event(
        self,
        proposal_ref: str,
        decide: Callable[[ProposalRecord], ProposalLifecycleEvent],
    ) -> ProposalEventResult | None:
        """在写事务中用最新记录计算决定。回读历史事件表示同一操作的重放。"""
        try:
            with self._lock, self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                record = self.get(proposal_ref)
                if record is None:
                    return None
                event = decide(record)
                history = record.history
                if event in history:
                    return ProposalEventResult(record, event, created=False)
                if event.proposal_ref != proposal_ref or event.prior_status != record.status.value:
                    raise ProposalPersistenceError("事件与当前提案状态不一致")
                self._insert_event(event, sequence=len(history))
                if (
                    event.event_type == "VERIFICATION" and event.prior_status == ProposalStatus.VERIFYING.value
                    and event.resulting_status in (ProposalStatus.CONFIRMED.value, ProposalStatus.EXPIRED.value)
                ):
                    archive_ref = proposal_ref.replace("proposal:", "evolution-archive:", 1)
                    self._conn.execute(
                        "INSERT INTO evolution_archive (archive_ref, proposal_ref, decision_event_ref) "
                        "VALUES (?, ?, ?)", (archive_ref, proposal_ref, event.event_ref),
                    )
                current = replace(record, later_events=(*record.later_events, event))
                return ProposalEventResult(current, event, created=True)
        except sqlite3.Error as exc:
            raise ProposalPersistenceError("提案生命周期事件写入失败") from exc

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteProposalStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
