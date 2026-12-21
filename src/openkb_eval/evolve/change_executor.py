"""进化变更对象的统一执行器协议与公共实现。

权威文档 §3.4.8 规定进化阶段可落地的变更对象只有三类：
    - 阈值调整（劣化规则阈值）
    - 红队库入库（安全数据集样本）
    - 裁判重校准（LLM 裁判权重/锚定集）

三者都是「评测系统自身的可回滚状态」，不是被测知识库，也不存在
「磁盘 JSON 配置文件」这一对象。本模块为三类执行器提供统一协议
（:class:`ChangeExecutor`）与公共实现（:class:`StatefulChangeExecutor`），
后者提供原子写、操作日志与版本摘要等已验证的公共逻辑。

统一协议对宿主暴露两个能力：
    - 实施（apply）与实施回执查询（lookup_implementation）
    - 撤销（execute_rollback）与撤销回执查询（lookup_rollback）

各执行器绑定各自的真实存储，不 mock：阈值写回规则 YAML，红队库写回
SEC-D 数据集，裁判写回校准状态。
"""

from __future__ import annotations

import json
import os
import sqlite3
from abc import ABC, abstractmethod
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol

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


class ChangeExecutor(Protocol):
    """三类变更对象（阈值/红队库/裁判）的统一执行器接口。

    协议对宿主（:class:`EvolutionRuntime`）隐藏「改哪个文件 / 哪个数据集」，
    只暴露实施与撤销两对能力。``config_executor`` 参数与 ``rollback`` 参数的
    装配对象都应实现本协议。
    """

    def apply(
        self, request: ImplementationRequest, source: ProposalSubmission, *,
        expected_version: str | None = None,
    ) -> None: ...

    def lookup_implementation(
        self, request: ImplementationRequest,
    ) -> ImplementationReceipt | None: ...

    def execute_rollback(self, request: RollbackRequest) -> RollbackReceipt: ...

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None: ...

    def validate_recorded_implementation(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: ImplementationReceipt,
    ) -> None: ...


class StatefulChangeExecutor(ABC):
    """有状态变更执行器的公共基类。

    提供原子写（``_replace``）、操作日志（``_journal``）与版本摘要（``_digest``）
    等已验证的公共逻辑。子类只需实现三个抽象方法：
        - :meth:`read_state`：读当前可回滚状态
        - :meth:`write_state`：原子写入新状态
        - :meth:`validate_change`：校验一次变更请求是否落在本执行器绑定的对象上

    子类负责把 ``change_content.before/after`` 映射到自身存储的真实结构。
    """

    def __init__(self, *, target_id: str, component: str, journal_path: Path | str) -> None:
        if not target_id.strip():
            raise ValueError("变更执行器须绑定目标标识")
        if not component.strip():
            raise ValueError("变更执行器须绑定目标组件")
        self.target_id = target_id
        self.component = component
        self._journal_path = Path(journal_path)

    # -- 子类契约 ---------------------------------------------------------

    @abstractmethod
    def read_state(self) -> dict[str, Any]:
        """返回当前可回滚状态的完整快照（用于版本摘要与恢复）。"""

    @abstractmethod
    def write_state(self, state: dict[str, Any]) -> None:
        """原子写入新状态。调用方保证 ``state`` 已通过校验。"""

    @abstractmethod
    def validate_change(
        self, request: ImplementationRequest, source: ProposalSubmission,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """校验并归一化一次变更，返回 ``(before_state, after_state)`` 两个完整状态快照。

        ``before_state`` 是变更前的完整可回滚状态（含未变部分），``after_state``
        是变更后的完整状态。两者直接用于 :meth:`write_state` 写入，因此支持
        「新增 / 修改 / 删除」任意形态（新增键、删除键、改值），不受「顶层键
        替换」这一 JSON 配置语义约束。

        校验失败抛 :class:`ProposalLifecycleError`（``CONFIG_CHANGE_INVALID``）。
        """

    # -- 公共实现 ---------------------------------------------------------

    def current_version(self) -> str:
        return _digest(self.read_state())

    def _replace(self, raw: str) -> None:
        """原子写文本内容（临时文件 + fsync + replace），保留原文件权限。"""
        target = self._journal_path
        temporary = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent, delete=False,
            ) as file:
                temporary = Path(file.name)
                file.write(raw + "\n")
                file.flush()
                os.fsync(file.fileno())
            if target.exists():
                temporary.chmod(target.stat().st_mode & 0o777)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _journal(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self._journal_path) + ".operations.sqlite3")
        db.execute("""
            CREATE TABLE IF NOT EXISTS operation(
                kind TEXT NOT NULL, proposal TEXT NOT NULL, request TEXT NOT NULL,
                binding TEXT NOT NULL, before_version TEXT, after_version TEXT,
                restore_json TEXT, receipt TEXT, PRIMARY KEY(kind,proposal,request)
            )
        """)
        return db

    def _check(self, request: ImplementationRequest | RollbackRequest) -> None:
        if (request.target_id, request.target_component) != (self.target_id, self.component):
            raise ProposalLifecycleError("CONFIG_SCOPE_MISMATCH", "请求超出执行端绑定的目标")

    # -- 实施 -------------------------------------------------------------

    def apply(
        self, request: ImplementationRequest, source: ProposalSubmission, *,
        expected_version: str | None = None,
    ) -> None:
        self._check(request)
        try:
            before_state, after_state = self.validate_change(request, source)
        except ProposalLifecycleError:
            # G4-C recovery: the old operation is still pending (no receipt),
            # the process died after writing the desired state but before the
            # journal receipt committed.  Complete only the exact bound
            # operation when the current target already equals its desired
            # state; never treat an arbitrary drifted file as success.
            with closing(self._journal()) as db:
                row = db.execute(
                    "SELECT binding, after_version, receipt FROM operation "
                    "WHERE kind='apply' AND proposal=? AND request=?",
                    (request.proposal_ref, request.request_id),
                ).fetchone()
            binding = _digest(asdict(request))
            if not (
                row is not None and row[0] == binding and row[2] is None
                and row[1] is not None and self.current_version() == row[1]
            ):
                raise
            self._execute(request, None, {}, expected_version=None)
            return
        if before_state == after_state:
            raise ProposalLifecycleError("CONFIG_CHANGE_INVALID", "变更前后状态相同")
        self._execute(request, before_state, after_state, expected_version=expected_version)

    def lookup_implementation(self, request: ImplementationRequest) -> ImplementationReceipt | None:
        receipt = self._receipt("apply", request)
        return ImplementationReceipt.model_validate_json(receipt) if receipt else None

    def validate_recorded_implementation(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: ImplementationReceipt,
    ) -> None:
        """Validate a historical APPLIED receipt without mutating target or journal.

        Receipt existence alone is insufficient: the stable request binding,
        stored executor row, before snapshot digest and declared proposal
        payload must all describe the same operation.  This read-only check is
        used before an old main-database gap is backfilled; it never awards a
        new implementation or hides a drifted target.
        """
        self._check(request)
        try:
            if not isinstance(receipt, ImplementationReceipt):
                raise ValueError("expected ImplementationReceipt")
            receipt = ImplementationReceipt.model_validate(receipt)
        except (TypeError, ValueError) as exc:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_INVALID", "历史执行回执结构无效",
            ) from exc
        for field in (
            "proposal_ref", "request_id", "executor_id", "target_id",
            "target_component", "is_mock",
        ):
            if getattr(receipt, field) != getattr(request, field):
                raise ProposalLifecycleError(
                    "RECOVERY_RECEIPT_BINDING_MISMATCH",
                    f"历史回执的 {field} 与原请求不一致",
                )
        if receipt.status != "APPLIED":
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_NOT_APPLIED", "原请求只有非成功回执，不能补录为 APPLIED",
            )
        if (
            receipt.before_version is None or receipt.after_version is None
            or receipt.before_version == receipt.after_version
            or receipt.effective_at is None
        ):
            raise ProposalLifecycleError("RECOVERY_RECEIPT_INVALID", "历史成功回执缺少完整前后版本")
        binding = _digest(asdict(request))
        with closing(self._journal()) as db:
            row = db.execute(
                "SELECT binding,before_version,after_version,restore_json,receipt "
                "FROM operation WHERE kind='apply' AND proposal=? AND request=?",
                (request.proposal_ref, request.request_id),
            ).fetchone()
        if row is None or row[0] != binding or row[4] is None:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_BINDING_MISMATCH", "执行器账本中没有该原请求的已绑定成功回执",
            )
        if row[1] != receipt.before_version or row[2] != receipt.after_version:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_VERSION_MISMATCH", "执行器账本前后版本与历史回执不一致",
            )
        try:
            stored = json.loads(row[4])
            validated = ImplementationReceipt.model_validate(stored)
            restore = json.loads(row[3])
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_INVALID", "执行器账本的回执或原基线快照无法核验",
            ) from exc
        if validated != receipt:
            raise ProposalLifecycleError(
                "RECOVERY_RECEIPT_MISMATCH", "执行器回执查询结果与账本原件不一致",
            )
        if not isinstance(restore, dict) or _digest(restore) != receipt.before_version:
            raise ProposalLifecycleError(
                "RECOVERY_BASELINE_DIGEST_MISMATCH", "原基线快照摘要与历史回执 before_version 不一致",
            )
        if self.current_version() != receipt.after_version:
            raise ProposalLifecycleError(
                "RECOVERY_TARGET_DRIFT", "历史成功回执 after_version 与当前受控目标不一致",
            )
        self._validate_recorded_payload(request, source, receipt, restore)

    def _validate_recorded_payload(
        self, request: ImplementationRequest, source: ProposalSubmission,
        receipt: ImplementationReceipt, restore: dict[str, Any],
    ) -> None:
        """Subclass hook: compare the original proposal payload with trusted versions."""
        raise ProposalLifecycleError(
            "RECOVERY_PAYLOAD_VALIDATOR_MISSING", "该执行器不支持历史参数与原回执的独立核对",
        )

    # -- 撤销 -------------------------------------------------------------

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
        try:
            before_state = json.loads(row[0])
        except (TypeError, json.JSONDecodeError) as exc:
            raise ProposalLifecycleError("CONFIG_SNAPSHOT_INVALID", "恢复快照损坏或无法解析") from exc
        # Validate the full snapshot before the first target write.  A
        # syntactically valid but modified snapshot (same schema, wrong
        # content/digest) must never be written over the target.
        if not isinstance(before_state, dict) or _digest(before_state) != request.restore_version:
            raise ProposalLifecycleError("CONFIG_SNAPSHOT_INVALID", "恢复快照摘要与原实施基线不一致")
        # A rollback can crash after writing the restored target (and journal
        # operation row) but before persisting the rollback receipt.  Complete
        # that exact bound pending operation when the target already equals
        # the verified restore snapshot; do not rewrite or reject as drift.
        binding = _digest(asdict(request))
        with closing(self._journal()) as db:
            pending = db.execute(
                "SELECT binding, receipt FROM operation WHERE kind='rollback' AND proposal=? AND request=?",
                (request.proposal_ref, request.request_id),
            ).fetchone()
        if (
            pending is not None and pending[0] == binding and pending[1] is None
            and self.current_version() == _digest(before_state)
        ):
            self._execute(request, None, before_state)
            receipt = self.lookup_rollback(request)
            if receipt is None:
                raise ProposalLifecycleError("CONFIG_RECEIPT_MISSING", "配置操作尚无回执")
            return receipt
        if self.current_version() != request.before_version:
            raise ProposalLifecycleError("CONFIG_ROLLBACK_DRIFT", "目标当前版本已漂移，不能执行恢复")
        self._execute(request, None, before_state)
        receipt = self.lookup_rollback(request)
        if receipt is None:
            raise ProposalLifecycleError("CONFIG_RECEIPT_MISSING", "配置操作尚无回执")
        return receipt

    def lookup_rollback(self, request: RollbackRequest) -> RollbackReceipt | None:
        receipt = self._receipt("rollback", request)
        return RollbackReceipt.model_validate_json(receipt) if receipt else None

    # -- 执行与回执（幂等 / 恢复语义，全量快照写入） ----------------------

    def _execute(
        self, request: ImplementationRequest | RollbackRequest,
        before: dict[str, Any] | None, after: dict[str, Any],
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
            current = self.read_state()
            version = _digest(current)
            if row is None:
                if db.execute("SELECT 1 FROM operation WHERE receipt IS NULL").fetchone():
                    raise ProposalLifecycleError("CONFIG_OPERATION_PENDING", "请先恢复原配置操作")
                # apply：expected = 变更前状态版本；rollback：expected = 生效后状态版本
                expected = (
                    request.before_version if undo
                    else (expected_version or _digest(before) if before is not None else version)
                )
                desired = request.restore_version if undo else _digest(after)
                if version != expected:
                    expected = None
                if before is not None and version != _digest(before):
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
                current = self.read_state()
                version = _digest(current)
            _, expected, desired, _ = row
            if expected and version == expected:
                self.write_state(after)
                version = self.current_version()
            success = bool(expected) and version == desired
            reason = None if success else "目标状态已漂移或版本不符"
            receipt_ref = "config-" + binding
            if undo:
                receipt = RollbackReceipt(
                    request_id=request.request_id, receipt_ref=receipt_ref,
                    implementation_event_ref=request.implementation_event_ref,
                    authorization_ref=request.authorization_ref, executor_id=request.executor_id,
                    target_id=self.target_id, target_component=self.component,
                    is_mock=request.is_mock, status="SUCCEEDED" if success else "FAILED",
                    executed_at=utcnow(),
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


__all__ = [
    "ChangeExecutor",
    "StatefulChangeExecutor",
    "encode_change",
    "digest_state",
]


def encode_change(data: object) -> str:
    """供子类与调用方复用的规范 JSON 编码。"""
    return _encode(data)


def digest_state(data: object) -> str:
    """供子类与调用方复用的规范状态摘要。"""
    return _digest(data)
