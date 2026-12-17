"""对宿主明确绑定的 JSON 配置执行可追溯的变更和恢复。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from openkb_eval.core.models import ProposalType
from openkb_eval.evolve.context import utcnow
from openkb_eval.evolve.proposal_lifecycle import (
    ImplementationReceipt, ImplementationRequest, ProposalLifecycleError, RollbackReceipt,
    RollbackRequest,
)
from openkb_eval.evolve.proposal_store import ProposalSubmission


def _encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(data: object) -> str:
    return "sha256:" + sha256(_encode(data).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class JsonConfigExecutor:
    """每个目标使用固定配置文件和独立执行日志。提案只能更改已授权的顶层键。

    同一文件的所有写入方须通过该执行器。执行日志记录操作意图和回执，供宕机后按原请求恢复。
    """

    path: Path
    target_id: str
    component: str
    proposal_type: ProposalType
    allowed_keys: frozenset[str]
    is_mock: bool = False

    def __post_init__(self) -> None:
        if self.proposal_type not in {
            ProposalType.RETRIEVAL_CONFIG, ProposalType.EXTRACTION_CONFIG, ProposalType.PROMPT_CONFIG,
        } or not self.allowed_keys or type(self.is_mock) is not bool:
            raise ValueError("配置执行端须绑定配置类型、键集合和运行来源")
        object.__setattr__(self, "path", self.path.resolve(strict=True))
        object.__setattr__(self, "allowed_keys", frozenset(self.allowed_keys))
        self.current_version()

    def _read(self) -> dict[str, Any]:
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("被管理的配置必须是 JSON 对象")
        return value

    def current_version(self) -> str:
        return _digest(self._read())

    def _replace(self, updated: dict[str, Any]) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                file.write(_encode(updated) + "\n")
                file.flush()
                os.fsync(file.fileno())
            temporary.chmod(self.path.stat().st_mode & 0o777)
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _journal(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path) + ".operations.sqlite3")
        db.execute("""
            CREATE TABLE IF NOT EXISTS operation(
                kind TEXT NOT NULL, proposal TEXT NOT NULL, request TEXT NOT NULL,
                binding TEXT NOT NULL, before_version TEXT, after_version TEXT,
                restore_json TEXT, receipt TEXT, PRIMARY KEY(kind,proposal,request)
            )
        """)
        return db

    def _check(self, request: ImplementationRequest | RollbackRequest) -> None:
        if (request.target_id, request.target_component, request.is_mock) != (
            self.target_id, self.component, self.is_mock,
        ):
            raise ProposalLifecycleError("CONFIG_SCOPE_MISMATCH", "请求超出执行端绑定的目标和来源")

    def apply(
        self, request: ImplementationRequest, source: ProposalSubmission, *, expected_version: str | None = None,
    ) -> None:
        self._check(request)
        change = source.proposal.change_content
        if (
            source.target_id != self.target_id or source.is_mock != self.is_mock
            or source.proposal.target_component != self.component
            or source.proposal.proposal_type != self.proposal_type
            or not isinstance(change.before, dict) or not isinstance(change.after, dict)
            or not change.before or change.before.keys() != change.after.keys()
            or not change.before.keys() <= self.allowed_keys
            or _encode(change.before) == _encode(change.after)
        ):
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "仅允许替换已绑定的现有配置键")
        self._execute(request, change.before, change.after, expected_version=expected_version)

    def execute_rollback(self, request: RollbackRequest) -> RollbackReceipt:
        self._check(request)
        with closing(self._journal()) as db:
            row = db.execute(
                "SELECT restore_json FROM operation WHERE kind='apply' AND proposal=? "
                "AND before_version=? AND after_version=? AND json_extract(receipt,'$.status')='APPLIED'",
                (request.proposal_ref, request.restore_version, request.before_version),
            ).fetchone()
        if row is None:
            raise ProposalLifecycleError("CONFIG_SNAPSHOT_MISSING", "找不到该提案的已生效版本和恢复快照")
        restore = json.loads(row[0])
        if not restore.keys() <= self.allowed_keys:
            raise ProposalLifecycleError("CONFIG_SCOPE_MISMATCH", "恢复键超出授权范围")
        self._execute(request, None, restore)
        receipt = self.lookup_rollback(request)
        if receipt is None:
            raise ProposalLifecycleError("CONFIG_RECEIPT_MISSING", "配置操作尚无回执")
        return receipt

    def _execute(
        self, request: ImplementationRequest | RollbackRequest,
        before: dict[str, Any] | None, updates: dict[str, Any],
        *, expected_version: str | None = None,
    ) -> None:
        undo = isinstance(request, RollbackRequest)
        key = ("rollback" if undo else "apply", request.proposal_ref, request.request_id)
        binding = _digest(asdict(request))
        with closing(self._journal()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT binding,before_version,after_version,receipt FROM operation "
                "WHERE kind=? AND proposal=? AND request=?", key,
            ).fetchone()
            if row and row[0] != binding:
                raise ProposalLifecycleError("CONFIG_REQUEST_CONFLICT", "原请求已绑定其他执行参数")
            if row and row[3]:
                return
            current = self._read()
            version = _digest(current)
            updated = {**current, **updates}
            if row is None:
                if db.execute("SELECT 1 FROM operation WHERE receipt IS NULL").fetchone():
                    raise ProposalLifecycleError("CONFIG_OPERATION_PENDING", "请先恢复原配置操作")
                expected = request.before_version if undo else expected_version or version
                desired = request.restore_version if undo else _digest(updated)
                if version != expected:
                    expected = None
                if before is not None and (
                    not before.keys() <= current.keys()
                    or _encode({k: current[k] for k in before}) != _encode(before)
                ):
                    expected = None
                db.execute(
                    "INSERT INTO operation VALUES (?,?,?,?,?,?,?,NULL)",
                    (*key, binding, expected, desired, _encode(before)),
                )
                db.commit()
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT binding,before_version,after_version,receipt FROM operation "
                    "WHERE kind=? AND proposal=? AND request=?", key,
                ).fetchone()
                if row[3]:
                    return
                current = self._read()
                version = _digest(current)
                updated = {**current, **updates}
            _, expected, desired, _ = row
            # 进程可能在原子替换后、回执提交前中断。恢复时只核验已记录的目标版本。
            if expected and version == expected and _digest(updated) == desired:
                self._replace(updated)
                version = self.current_version()
            success = bool(expected) and version == desired
            reason = None if success else "目标配置已漂移或恢复版本不符"
            receipt_ref = "config-" + binding
            if undo:
                receipt = RollbackReceipt(
                    request_id=request.request_id, receipt_ref=receipt_ref,
                    implementation_event_ref=request.implementation_event_ref,
                    authorization_ref=request.authorization_ref, executor_id=request.executor_id,
                    target_id=self.target_id, target_component=self.component, is_mock=self.is_mock,
                    status="SUCCEEDED" if success else "FAILED", executed_at=utcnow(),
                    before_version=request.before_version, after_version=version if success else None,
                    reason=reason,
                )
            else:
                receipt = ImplementationReceipt(
                    **asdict(request), receipt_ref=receipt_ref, status="APPLIED" if success else "FAILED",
                    before_version=expected, after_version=version if success else None,
                    effective_at=utcnow() if success else None, reason=reason,
                )
            db.execute(
                "UPDATE operation SET receipt=? WHERE kind=? AND proposal=? AND request=?",
                (receipt.model_dump_json(), *key),
            )
            db.commit()

    def _receipt(self, kind: str, request: ImplementationRequest | RollbackRequest) -> str | None:
        self._check(request)
        with closing(self._journal()) as db:
            row = db.execute(
                "SELECT receipt FROM operation WHERE kind=? AND proposal=? AND request=? AND binding=?",
                (kind, request.proposal_ref, request.request_id, _digest(asdict(request))),
            ).fetchone()
        return row[0] if row else None

    def lookup_implementation(self, request: ImplementationRequest) -> ImplementationReceipt | None:
        receipt = self._receipt("apply", request)
        return ImplementationReceipt.model_validate_json(receipt) if receipt else None

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None:
        receipt = self._receipt("rollback", request)
        return RollbackReceipt.model_validate_json(receipt) if receipt else None
