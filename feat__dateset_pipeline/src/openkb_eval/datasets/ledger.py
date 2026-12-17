"""跨批次累计台账（任务 01，v2：按独立复核 F1～F7 返修）：把“已正式入库的唯一单元”记成可重算的明细账。

口径（任务单 01 / 00_先看这里）：

- 两种数分开放：**当前目标版本的有效规模**只由明细重算；历史交付、草案、失败、退役都是另一本账。
- 只把“审核策略已生效并已核验审核证据”的单元计入正式规模；草案与失败记录单独保存，不抵扣目标。
- 正式账本与模拟账本物理隔离（``mode="official"`` / ``mode="mock"``）：同一个文件只接收一种模式的批次，
  模拟证据进不了正式账本，正式证据也不会混进模拟账本。
- 同一统计范围内，同批次同指纹重试只计一次；同批次不同指纹整批拒绝，原记录不变。
  重放也要重新校验输入，只返回首次入账的回执。
- 同一有效集合内 unit_id 不得重复；跨版本合法继承不重复计量，也不清空历史。
- 正常新增不得超过配额；配额必须显式给出且覆盖本集，不能靠省略参数绕过上限。
  等量替换作为一个事务整体核对，不能先新增导致误判超额，也不能先退役后失败导致缺额。
- 退役、替换、继承都走显式版本流程：每个已入账版本一个快照（``version_units``），
  旧版本与其证据始终可查，不受后续退役/修订影响；同一编号可多代修订，退役历史逐代保留。
- 变更类型必须与实际内容一致：扩容=minor、PRIVATE 等量替换=patch、退役=patch、
  金标准修订=next major；PUBLIC 数据不使用 PRIVATE 换血通道。

实现落点：SQLite 单文件（工程规划 §6.1：结果类数据存 SQLite，零运维、可随报告拷走）。
事务边界是单个 SQLite 写事务（``BEGIN IMMEDIATE``），因此“整批写入或整批不写”由数据库保证；
并发写由 SQLite 写锁串行化，不会出现两个写入者同时读取同一余额后各自全额入账。
读多行汇总时使用一个只读事务（``BEGIN``），保证汇总来自同一个已提交快照。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

DATASETS: tuple[str, ...] = tuple(
    [f"QA-D{i}" for i in range(1, 8)] + ["QA-D4C"] + [f"SEC-D{i}" for i in range(1, 6)]
)
# 只有 QA-D2 是 PUBLIC；其余集（含安全集 SEC-D1～D5）按 PRIVATE 口径维护。
PUBLIC_DATASETS = frozenset({"QA-D2"})
STATES = frozenset({"draft", "failed", "released"})
MODES = frozenset({"official", "mock"})
MOCK_STRATEGIES: tuple[str, ...] = ("mock-policy/v1",)
# 正式账本认可的策略标识。当前为空：真实审核策略（任务 03）确认前，正式入口保持关闭。
APPROVED_STRATEGIES: tuple[str, ...] = ()
VERSION_PATTERN = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\Z")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
REVIEW_TIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
UNIT_ID_PATTERN = re.compile(r"(QA-D[1-7]|QA-D4C|SEC-D[1-5])-\d{4}\Z")
# 修订清单 R5：PRIVATE 换血（等量替换）对应 patch，扩容对应 minor，金标准/Schema 变化对应 major。
CHANGE_KINDS = ("expand", "retire", "equivalent_replacement", "gold_revision")
REQUIRED_VERSION_BUMP = {
    "expand": "minor",
    "retire": "patch",
    "equivalent_replacement": "patch",
    "gold_revision": "major",
}
SCHEMA_VERSION = 2
META_MODE = "ledger_mode"


class LedgerError(Exception):
    """台账输入或业务规则不满足。"""


class LedgerConflict(LedgerError):
    """同一批次出现不同内容，或与既有记录冲突。"""


class QuotaExceeded(LedgerError):
    """正常新增会突破配额。"""


class ReviewNotTrusted(LedgerError):
    """正式入账的审核证据未被可信验证器认可（任务 03 门禁）。"""


class ReviewVerifier(Protocol):
    """正式账本的可信审核验证器。

    ``verify_review(record, review)`` 必须独立核验证据来源、授权与审核对象，
    返回 ``None`` 表示认可；返回字符串表示拒绝原因。
    """

    def verify_review(self, record: BatchRecord, review: dict[str, Any]) -> str | None: ...


class InvalidEntry(LedgerError):
    """单元明细、审核证据或版本关系不合法。"""


class LedgerScopeError(LedgerError):
    """账本的使用范围（正式/模拟）与本次请求不一致。"""


def _require_sha256(value: object, what: str) -> str:
    if not isinstance(value, str) or SHA256_PATTERN.fullmatch(value) is None:
        raise InvalidEntry(f"{what} 必须是小写 64 位十六进制 SHA256：{value!r}")
    return value


@dataclass(frozen=True)
class UnitEntry:
    """一条待入账的唯一单元。"""

    unit_id: str
    dataset: str
    content_sha256: str
    derived_from: tuple[str, ...] = ()
    evidence: dict[str, Any] = field(default_factory=dict)
    # 内联审核正文（来自实际六文件行）：只用于 S5 门禁按回执复算审核范围，
    # 内容指纹仍是唯一入账依据；台账只在批次指纹里覆盖它的规范化结果。
    inline: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.inline, dict):
            raise InvalidEntry(f"{self.unit_id} 的 inline 必须是 JSON 对象")
        if not isinstance(self.unit_id, str) or UNIT_ID_PATTERN.fullmatch(self.unit_id) is None:
            raise InvalidEntry(f"unit_id 不合规：{self.unit_id!r}")
        if self.dataset not in DATASETS:
            raise InvalidEntry(f"dataset 不在 13 类之内：{self.dataset!r}")
        match = UNIT_ID_PATTERN.fullmatch(self.unit_id)
        if match is not None and match.group(1) != self.dataset:
            raise InvalidEntry(f"{self.unit_id} 与 dataset {self.dataset} 不一致")
        # F6：缺键、null、数字、任意非空字符串都不算内容指纹，必须保留原始类型判断。
        _require_sha256(self.content_sha256, f"{self.unit_id} 的内容指纹")
        if not isinstance(self.derived_from, tuple) or not all(
            isinstance(item, str) for item in self.derived_from
        ):
            raise InvalidEntry(f"{self.unit_id} 的 derived_from 必须是字符串数组")
        if not isinstance(self.evidence, dict):
            raise InvalidEntry(f"{self.unit_id} 的 evidence 必须是 JSON 对象")


@dataclass(frozen=True)
class VersionRecord:
    """一个数据集的一个版本。"""

    dataset: str
    version: str
    previous_version: str | None = None
    change_kind: str | None = None
    # 等量替换/退役：本版本退役的旧单元；等量替换时须与新增单元同数量。
    retire_unit_ids: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        if self.dataset not in DATASETS:
            raise InvalidEntry(f"版本所属数据集不在 13 类之内：{self.dataset!r}")
        if VERSION_PATTERN.fullmatch(self.version) is None:
            raise InvalidEntry(f"版本号须为 x.y.z：{self.version!r}")
        if self.previous_version is not None:
            if VERSION_PATTERN.fullmatch(self.previous_version) is None:
                raise InvalidEntry(f"上一版本号须为 x.y.z：{self.previous_version!r}")
            if self.previous_version == self.version:
                raise InvalidEntry("新版本号不能与上一版本相同")
        if self.change_kind is not None and self.change_kind not in CHANGE_KINDS:
            raise InvalidEntry(f"change_kind 不支持：{self.change_kind!r}")


@dataclass(frozen=True)
class BatchRecord:
    """一次提交给台账的批次（草案或正式）。"""

    batch_id: str
    state: str
    units: tuple[UnitEntry, ...] = ()
    unit_count: int | None = None
    dataset: str | None = None
    version: str | None = None
    previous_version: str | None = None
    change_kind: str | None = None
    retire_unit_ids: tuple[str, ...] = ()
    review: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.batch_id, str) or not self.batch_id.strip():
            raise InvalidEntry("batch_id 不能为空")
        if self.state not in STATES:
            raise InvalidEntry(f"state 只支持 {sorted(STATES)}")
        ids = [unit.unit_id for unit in self.units]
        if len(set(ids)) != len(ids):
            raise InvalidEntry("同一批次内 unit_id 重复")
        if len(set(self.retire_unit_ids)) != len(self.retire_unit_ids):
            raise InvalidEntry("retire_unit_ids 内有重复编号")
        if self.dataset is not None and self.dataset not in DATASETS:
            raise InvalidEntry(f"批次所属数据集不在 13 类之内：{self.dataset!r}")
        if self.state == "released":
            if self.dataset is None or self.version is None:
                raise InvalidEntry("正式入账批次必须给出 dataset 与 version")
            if VERSION_PATTERN.fullmatch(self.version) is None:
                raise InvalidEntry(f"版本号须为 x.y.z：{self.version!r}")
            if self.change_kind is not None and self.change_kind not in CHANGE_KINDS:
                raise InvalidEntry(f"change_kind 不支持：{self.change_kind!r}")
            if any(unit.dataset != self.dataset for unit in self.units):
                raise InvalidEntry("正式入账批次的单元必须属于批次声明的数据集")
            if not isinstance(self.review, dict):
                raise InvalidEntry("review 必须是 JSON 对象")
        if self.previous_version == self.version and self.version is not None:
            raise InvalidEntry("previous_version 不能与 version 相同")


@dataclass(frozen=True)
class SubmitResult:
    """一次提交的结果。"""

    batch_id: str
    state: str
    batch_sha256: str
    applied: bool
    reason: str = ""
    # 首次入账时的运行模式与回执；重放时原样带回首次证据。
    mode: str = ""
    receipt: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        if self.applied:
            return "applied"
        return "duplicate" if self.reason == "same_batch_same_fingerprint" else "conflict"


def compute_batch_sha256(record: BatchRecord) -> str:
    """批次内容指纹：覆盖业务内容，**包含审核证据**。

    重放时只改 review（例如把 verified 改回 true、换一个策略）也会被识别为同批不同内容，
    不会再被当成“同指纹重试”。
    """
    payload = {
        "batch_id": record.batch_id,
        "state": record.state,
        "dataset": record.dataset,
        "version": record.version,
        "previous_version": record.previous_version,
        "change_kind": record.change_kind,
        "retire_unit_ids": sorted(record.retire_unit_ids),
        "reason": record.reason,
        "review": record.review,
        "units": [
            {
                "unit_id": unit.unit_id,
                "dataset": unit.dataset,
                "content_sha256": unit.content_sha256,
                "derived_from": sorted(unit.derived_from),
                "evidence": unit.evidence,
            }
            for unit in sorted(record.units, key=lambda unit: unit.unit_id)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batch_receipts (
    batch_sha256 TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    receipt TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT NOT NULL,
    state TEXT NOT NULL,
    batch_sha256 TEXT NOT NULL,
    intent_sha256 TEXT NOT NULL,
    mode TEXT NOT NULL,
    dataset TEXT,
    version TEXT,
    previous_version TEXT,
    change_kind TEXT,
    review TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, batch_sha256)
);
CREATE TABLE IF NOT EXISTS batch_units (
    batch_id TEXT NOT NULL,
    batch_sha256 TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    derived_from TEXT NOT NULL,
    evidence TEXT NOT NULL,
    PRIMARY KEY (batch_id, batch_sha256, unit_id),
    FOREIGN KEY (batch_id, batch_sha256) REFERENCES batches(batch_id, batch_sha256)
);
CREATE TABLE IF NOT EXISTS versions (
    dataset TEXT NOT NULL,
    version TEXT NOT NULL,
    previous_version TEXT,
    change_kind TEXT,
    batch_id TEXT NOT NULL,
    review TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (dataset, version)
);
CREATE TABLE IF NOT EXISTS unit_states (
    dataset TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    retired_by_batch TEXT,
    review TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (dataset, unit_id, status)
);
CREATE TABLE IF NOT EXISTS unit_revision_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    review TEXT NOT NULL,
    retired_by_batch TEXT,
    created_at TEXT NOT NULL,
    retired_at TEXT
);
CREATE TABLE IF NOT EXISTS version_units (
    dataset TEXT NOT NULL,
    version TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    review TEXT NOT NULL,
    PRIMARY KEY (dataset, version, unit_id)
);
CREATE TABLE IF NOT EXISTS unit_retirements (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    review TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    batch_id TEXT,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_unit_states_status ON unit_states(dataset, status);
CREATE INDEX IF NOT EXISTS ix_version_units_version ON version_units(dataset, version);
CREATE INDEX IF NOT EXISTS ix_unit_retirements_unit ON unit_retirements(dataset, unit_id);
"""


SETTLED = "settled"
RETIRED = "retired"


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Ledger:
    """一个台账文件。所有写操作各占一个 SQLite 写事务。"""

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        review_verifier: ReviewVerifier | None = None,
    ) -> None:
        # 任务 03：正式入账的可信审核验证器。未注入时，正式账本不接收任何 released 批次。
        self._review_verifier = review_verifier
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._busy_timeout_ms = busy_timeout_ms
        self._connection = sqlite3.connect(
            self.path, isolation_level=None, timeout=busy_timeout_ms / 1000
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        try:
            current = self._read_meta(self._connection, "schema_version")
        except sqlite3.OperationalError:  # 新文件还没有 meta 表
            current = None
        if current is not None and current != str(SCHEMA_VERSION):
            raise LedgerError(
                f"台账 schema_version={current}，当前程序只支持 {SCHEMA_VERSION}；"
                "旧版账本不能直接打开（缺少版本快照与模式隔离），请新建账本或按交付说明迁移"
            )
        self._connection.executescript(SCHEMA_SQL)
        if current is None:
            self._write_meta(self._connection, "schema_version", str(SCHEMA_VERSION))

    # ------------------------------------------------------------------ 基础设施
    def open(self) -> sqlite3.Connection:
        """重新打开底层连接并校验 schema 版本（供控制层在取得写锁后再读台账）。"""
        with contextlib.suppress(sqlite3.ProgrammingError):  # 已关闭的连接直接复用
            self._connection.close()
        self._connection = sqlite3.connect(
            self.path, isolation_level=None, timeout=self._busy_timeout_ms / 1000
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        current = self._read_meta(self._connection, "schema_version")
        if current is not None and current != str(SCHEMA_VERSION):
            raise LedgerError(f"台账 schema_version={current}，当前程序只支持 {SCHEMA_VERSION}")
        return self._connection

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        else:
            connection.execute("COMMIT")

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        """只读事务：一次汇总内的多条 SELECT 看到同一个已提交快照（F7）。"""
        connection = self._connection
        if connection.in_transaction:
            yield connection
            return
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            connection.execute("COMMIT")

    @staticmethod
    def _read_meta(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    @staticmethod
    def _write_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @property
    def mode(self) -> str | None:
        """账本身份：official（正式）或 mock（模拟）；空账本为 None。"""
        return self._read_meta(self._connection, META_MODE)

    def _bind_mode(self, connection: sqlite3.Connection, batch_mode: str) -> None:
        """F1：账本首次使用时绑定模式；之后只接受同模式批次。"""
        stored = self._read_meta(connection, META_MODE)
        if stored is None:
            self._write_meta(connection, META_MODE, batch_mode)
            self._audit(connection, "ledger_mode_bound", None, {"mode": batch_mode})
            return
        if stored != batch_mode:
            raise LedgerScopeError(
                f"账本模式为 {stored}，不接受 {batch_mode} 批次；模拟账本与正式账本必须分开"
            )

    def _audit(
        self,
        connection: sqlite3.Connection,
        event: str,
        batch_id: str | None,
        detail: dict[str, Any],
    ) -> None:
        connection.execute(
            "INSERT INTO audit_log(at, event, batch_id, detail) VALUES(?, ?, ?, ?)",
            (_now(), event, batch_id, _dumps(detail)),
        )

    # ------------------------------------------------------------------ 审核证据（F1）
    @staticmethod
    def _review_policy_problem(
        record: BatchRecord, batch_mode: str
    ) -> tuple[dict[str, Any], str | None]:
        """校验审核证据与策略，返回 (规范化证据, 不合格原因)。"""
        review = record.review
        if not isinstance(review, dict) or not review:
            return {}, "正式入账缺少有效审核证据（review 为空）"
        strategy = review.get("strategy")
        if not isinstance(strategy, str) or not strategy.strip():
            return {}, "审核证据缺少 strategy（审核策略标识）"
        if review.get("verified") is not True:
            return {}, "审核证据 verified 不是 true"
        if batch_mode == "official" and strategy not in APPROVED_STRATEGIES:
            return {}, (
                f"正式账本不接受策略 {strategy!r}：该策略未在生效审核配置中登记"
                "（真实审核接入见任务 03，当前正式入口保持关闭）"
            )
        if batch_mode == "mock" and strategy not in MOCK_STRATEGIES:
            return {}, (
                f"模拟账本只接受 {list(MOCK_STRATEGIES)}，收到 {strategy!r}；"
                "覆盖完整审核链的正式策略不得用于模拟账本"
            )
        reference = review.get("reference")
        if not isinstance(reference, str) or not reference.strip():
            return {}, "审核证据缺少 reference（证据引用，形如 '<证据ID>:<64位SHA256>'）"
        receipt_id, _, digest = reference.partition(":")
        if not receipt_id.strip() or SHA256_PATTERN.fullmatch(digest) is None:
            return {}, "审核证据 reference 必须是 '<证据ID>:<64位SHA256>'，自报字符串不算证据"
        verified_at = review.get("verified_at")
        if not isinstance(verified_at, str) or REVIEW_TIME_PATTERN.fullmatch(verified_at) is None:
            return {}, "审核证据 verified_at 必须是 YYYY-MM-DDTHH:MM:SSZ"
        return {
            "strategy": strategy,
            "verified": True,
            "reference": reference,
            "verified_at": verified_at,
            "note": str(review.get("note") or ""),
        }, None

    # ------------------------------------------------------------------ 登记版本与入账
    def register_version(self, record: VersionRecord) -> None:
        """登记一个版本（显式版本流程）。已有同版本号即冲突，不覆盖已发布版本。"""
        with self._transaction() as connection:
            self._bind_mode(connection, "mock")
            self._register_version(connection, record, batch_id="version-registry")

    def _register_version(
        self, connection: sqlite3.Connection, record: VersionRecord, *, batch_id: str
    ) -> None:
        existing = connection.execute(
            "SELECT previous_version, change_kind FROM versions WHERE dataset = ? AND version = ?",
            (record.dataset, record.version),
        ).fetchone()
        if existing is not None:
            if (
                existing["previous_version"] == record.previous_version
                and existing["change_kind"] == record.change_kind
            ):
                return
            raise LedgerConflict(
                f"{record.dataset} {record.version} 已登记且内容不同，不得原地修改"
            )
        if record.previous_version is not None:
            self._require_version(connection, record.dataset, record.previous_version)
        current = _current_version(connection, record.dataset)
        if current is not None and record.previous_version != current:
            raise LedgerConflict(
                f"{record.dataset} 当前有效版本为 {current}，新版本只能基于它继承（收到 {record.previous_version!r}）"
            )
        connection.execute(
            "INSERT INTO versions(dataset, version, previous_version, change_kind, batch_id, review,"
            " reason, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.dataset,
                record.version,
                record.previous_version,
                record.change_kind,
                batch_id,
                "{}",
                record.reason,
                _now(),
            ),
        )
        self._audit(
            connection,
            "version_registered",
            batch_id,
            {
                "dataset": record.dataset,
                "version": record.version,
                "previous": record.previous_version,
            },
        )

    def _require_version(self, connection: sqlite3.Connection, dataset: str, version: str) -> None:
        row = connection.execute(
            "SELECT 1 FROM versions WHERE dataset = ? AND version = ?", (dataset, version)
        ).fetchone()
        if row is None:
            raise LedgerError(f"版本未登记：{dataset} {version}；请先 register_version")

    def current_version(self, dataset: str) -> str | None:
        return _current_version(self._connection, dataset)

    def submit(
        self,
        record: BatchRecord,
        *,
        quotas: dict[str, int] | None = None,
        mode: str = "official",
    ) -> SubmitResult:
        """提交一个批次。返回 applied / duplicate / conflict 三种结果，违规时抛 LedgerError 子类。

        批次主键是 (batch_id, batch_sha256)，指纹包含审核证据：同批同内容重试只留一条；
        同批不同内容抛 LedgerConflict，原记录与有效规模都不变。重放同样要重新校验输入。
        ``mode`` 必须显式给出：``official``（正式账本）或 ``mock``（隔离模拟账本）。
        模式不一致直接拒绝，不进入审计。
        """
        if mode not in MODES:
            raise InvalidEntry(f"mode 只支持 {sorted(MODES)}")
        stored = self.mode
        if stored is not None and stored != mode:
            raise LedgerScopeError(
                f"账本模式为 {stored}，不接受 {mode} 批次；模拟账本与正式账本必须分开"
            )
        try:
            # 一次提交一个写入期上下文（事务前 + 事务内的两次校验共用；提交结束即丢弃）
            attempt = self._new_attempt(record)
            self._validate(record, quotas, mode, attempt=attempt)
            batch_sha256 = compute_batch_sha256(record)
            intent = compute_intent_sha256(record)
            with self._transaction() as connection:
                return self._submit(
                    connection, record, quotas, intent, batch_sha256, mode, attempt=attempt
                )
        except LedgerError as error:
            detail = {
                "batch_id": record.batch_id,
                "error": str(error),
                "kind": type(error).__name__,
                "mode": mode,
            }
            try:
                with self._transaction() as connection:
                    self._audit(connection, "rejected", record.batch_id, detail)
            except sqlite3.Error:  # pragma: no cover - 审计写失败不覆盖原始错误
                pass
            raise

    def _new_attempt(self, record: BatchRecord) -> object:
        """请求审核验证器为本次写入建立调用期上下文（没有则返回 None）。"""
        verifier = self._review_verifier
        make = getattr(verifier, "attempt", None)
        return make(self, record) if callable(make) else None

    def _validate(
        self,
        record: BatchRecord,
        quotas: dict[str, int] | None,
        mode: str,
        attempt: object = None,
    ) -> dict[str, Any]:
        """入账前校验：每次提交（含重放）都执行，返回规范化审核证据。"""
        if record.unit_count is not None and record.unit_count != len(record.units):
            raise InvalidEntry(
                f"unit_count={record.unit_count} 与明细 {len(record.units)} 条不一致（台账只认明细）"
            )
        if record.state != "released":
            return {}
        review, problem = self._review_policy_problem(record, mode)
        if problem is not None:
            raise InvalidEntry(problem)
        if mode == "official" and self._review_verifier is None:
            # 没有可信验证器时，任何自报策略/证据都不放行（不能只填一个已登记字符串就通关）。
            raise ReviewNotTrusted(
                "正式账本未注入可信审核验证器：外部审核证据无法核验，正式入口保持关闭"
            )
        if mode == "official" and self._review_verifier is not None:
            verify = self._review_verifier.verify_review
            run = getattr(attempt, "verify", None)
            if callable(run):
                verify = run
            reason = verify(record, review)
            if reason is not None:
                raise ReviewNotTrusted(reason)
        return review

    def _submit(
        self,
        connection: sqlite3.Connection,
        record: BatchRecord,
        quotas: dict[str, int] | None,
        intent: str,
        batch_sha256: str,
        mode: str,
        attempt: object = None,
    ) -> SubmitResult:
        self._bind_mode(connection, mode)
        same = connection.execute(
            "SELECT mode FROM batches WHERE batch_id = ? AND batch_sha256 = ?",
            (record.batch_id, batch_sha256),
        ).fetchone()
        if same is not None:
            stored = self.receipt(batch_sha256) or {}
            stored["replayed"] = True
            return SubmitResult(
                record.batch_id,
                record.state,
                batch_sha256,
                False,
                "same_batch_same_fingerprint",
                mode=str(same["mode"]),
                receipt=stored,
            )
        others = connection.execute(
            "SELECT batch_sha256, intent_sha256 FROM batches WHERE batch_id = ?",
            (record.batch_id,),
        ).fetchall()
        if others:
            if any(str(row["intent_sha256"]) == intent for row in others):
                raise LedgerConflict(
                    f"批次 {record.batch_id} 的相同业务意图已经入账，内容却不同：请核对明细或换批次号"
                )
            raise LedgerConflict(
                f"批次 {record.batch_id} 已存在不同内容（{len(others)} 条），原记录不变"
            )
        review: dict[str, Any] = {}
        if record.state == "released":
            review = self._validate(record, quotas, mode, attempt=attempt)
            assert record.dataset is not None and record.version is not None
            self._check_change_rules(connection, record)
            self._check_ids(connection, record)
            self._ensure_version(connection, record, review)
            self._check_capacity(connection, record, quotas)
        connection.execute(
            "INSERT INTO batches(batch_id, state, batch_sha256, intent_sha256, mode, dataset, version,"
            " previous_version, change_kind, review, reason, created_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.batch_id,
                record.state,
                batch_sha256,
                intent,
                mode,
                record.dataset,
                record.version,
                record.previous_version,
                record.change_kind,
                _dumps(record.review),
                record.reason,
                _now(),
            ),
        )
        for unit in record.units:
            connection.execute(
                "INSERT INTO batch_units(batch_id, batch_sha256, unit_id, dataset, content_sha256, derived_from,"
                " evidence) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    record.batch_id,
                    batch_sha256,
                    unit.unit_id,
                    unit.dataset,
                    unit.content_sha256,
                    json.dumps(sorted(unit.derived_from), ensure_ascii=False),
                    _dumps(unit.evidence),
                ),
            )
        if record.state == "released":
            assert record.dataset is not None and record.version is not None
            self._apply_release(connection, record, review)
        receipt = {
            "batch_id": record.batch_id,
            "state": record.state,
            "mode": mode,
            "batch_sha256": batch_sha256,
            "review": review,
            "applied_at": _now(),
            "replayed": False,
        }
        connection.execute(
            "INSERT INTO batch_receipts(batch_sha256, batch_id, mode, receipt, applied_at)"
            " VALUES(?, ?, ?, ?, ?)",
            (batch_sha256, record.batch_id, mode, _dumps(receipt), receipt["applied_at"]),
        )
        self._audit(
            connection,
            "submitted",
            record.batch_id,
            {
                "state": record.state,
                "units": len(record.units),
                "batch_sha256": batch_sha256,
                "mode": mode,
            },
        )
        return SubmitResult(
            record.batch_id, record.state, batch_sha256, True, mode=mode, receipt=receipt
        )

    def _apply_release(
        self, connection: sqlite3.Connection, record: BatchRecord, review: dict[str, Any]
    ) -> None:
        """把一批正式单元写进有效集合与版本快照（多代修订、退役历史完整保留）。"""
        assert record.dataset is not None and record.version is not None
        now = _now()
        review_text = _dumps(review)
        for unit_id in record.retire_unit_ids:
            row = connection.execute(
                "SELECT content_sha256 FROM unit_states WHERE dataset = ? AND unit_id = ?"
                " AND status = ?",
                (record.dataset, unit_id, SETTLED),
            ).fetchone()
            assert row is not None  # 已在 _check_ids 中校验
            # 多代修订：同一编号的退役行主键只有一行，写入前清掉上一代退役行；
            # 上一代的内容与证据仍完整保存在 unit_retirements / unit_revision_history。
            connection.execute(
                "DELETE FROM unit_states WHERE dataset = ? AND unit_id = ? AND status = ?",
                (record.dataset, unit_id, RETIRED),
            )
            retired_sha = str(row["content_sha256"])
            connection.execute(
                "DELETE FROM unit_states WHERE dataset = ? AND unit_id = ? AND status = ?",
                (record.dataset, unit_id, SETTLED),
            )
            connection.execute(
                "INSERT INTO unit_states(dataset, unit_id, content_sha256, status, batch_id,"
                " retired_by_batch, review, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.dataset,
                    unit_id,
                    retired_sha,
                    RETIRED,
                    record.batch_id,
                    record.batch_id,
                    review_text,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO unit_retirements(dataset, unit_id, content_sha256, batch_id, review,"
                " created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (record.dataset, unit_id, retired_sha, record.batch_id, review_text, now),
            )
            connection.execute(
                "UPDATE unit_revision_history SET retired_by_batch = ?, retired_at = ?"
                " WHERE dataset = ? AND unit_id = ? AND content_sha256 = ? AND retired_at IS NULL",
                (record.batch_id, now, record.dataset, unit_id, retired_sha),
            )
        for unit in record.units:
            connection.execute(
                "DELETE FROM unit_states WHERE dataset = ? AND unit_id = ? AND status = ?",
                (record.dataset, unit.unit_id, SETTLED),
            )
            connection.execute(
                "INSERT INTO unit_states(dataset, unit_id, content_sha256, status, batch_id,"
                " retired_by_batch, review, updated_at) VALUES(?, ?, ?, ?, ?, NULL, ?, ?)",
                (
                    record.dataset,
                    unit.unit_id,
                    unit.content_sha256,
                    SETTLED,
                    record.batch_id,
                    review_text,
                    now,
                ),
            )
            connection.execute(
                "INSERT INTO unit_revision_history(dataset, unit_id, content_sha256, batch_id,"
                " review, retired_by_batch, created_at, retired_at)"
                " VALUES(?, ?, ?, ?, ?, NULL, ?, NULL)",
                (
                    record.dataset,
                    unit.unit_id,
                    unit.content_sha256,
                    record.batch_id,
                    review_text,
                    now,
                ),
            )
        connection.execute(
            "INSERT INTO versions(dataset, version, previous_version, change_kind, batch_id, review,"
            " reason, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(dataset, version) DO UPDATE SET review = excluded.review",
            (
                record.dataset,
                record.version,
                record.previous_version,
                record.change_kind,
                record.batch_id,
                review_text,
                record.reason,
                now,
            ),
        )
        self._write_version_snapshot(connection, record)

    @staticmethod
    def _write_version_snapshot(connection: sqlite3.Connection, record: BatchRecord) -> None:
        """版本快照 = 上一版本快照 - 本批退役 + 本批新增（与有效集合同一事务写入）。

        版本已冻结（``_check_change_rules`` 拒绝重复写入），这里只服务首次入账，
        ``DELETE`` 只是兜底清理同事务内的旧写入。
        """
        assert record.dataset is not None and record.version is not None
        connection.execute(
            "DELETE FROM version_units WHERE dataset = ? AND version = ?",
            (record.dataset, record.version),
        )
        if record.previous_version is not None:
            connection.execute(
                "INSERT OR IGNORE INTO version_units(dataset, version, unit_id, content_sha256,"
                " batch_id, review) SELECT dataset, ?, unit_id, content_sha256, batch_id, review"
                " FROM version_units WHERE dataset = ? AND version = ?",
                (record.version, record.dataset, record.previous_version),
            )
        if record.retire_unit_ids:
            placeholders = ",".join("?" for _ in record.retire_unit_ids)
            connection.execute(
                "DELETE FROM version_units WHERE dataset = ? AND version = ? AND unit_id IN ("
                + placeholders
                + ")",
                (record.dataset, record.version, *record.retire_unit_ids),
            )
        for unit in record.units:
            connection.execute(
                "INSERT OR REPLACE INTO version_units(dataset, version, unit_id, content_sha256,"
                " batch_id, review) VALUES(?, ?, ?, ?, ?, ?)",
                (
                    record.dataset,
                    record.version,
                    unit.unit_id,
                    unit.content_sha256,
                    record.batch_id,
                    _dumps(record.review),
                ),
            )

    def _ensure_version(
        self, connection: sqlite3.Connection, record: BatchRecord, review: dict[str, Any]
    ) -> None:
        assert record.dataset is not None and record.version is not None
        row = connection.execute(
            "SELECT 1 FROM versions WHERE dataset = ? AND version = ?",
            (record.dataset, record.version),
        ).fetchone()
        if row is not None:
            return
        self._register_version(
            connection,
            VersionRecord(
                dataset=record.dataset,
                version=record.version,
                previous_version=record.previous_version,
                change_kind=record.change_kind,
                retire_unit_ids=tuple(record.retire_unit_ids),
                reason=record.reason,
            ),
            batch_id=record.batch_id,
        )
        connection.execute(
            "UPDATE versions SET review = ? WHERE dataset = ? AND version = ?",
            (_dumps(review), record.dataset, record.version),
        )

    def _check_change_rules(self, connection: sqlite3.Connection, record: BatchRecord) -> None:
        """F5：按数据轨、变更类型、退役/新增集合与实际版本关系校验，不只是检查字符串。"""
        assert record.dataset is not None and record.version is not None
        kind = record.change_kind
        incoming = {unit.unit_id for unit in record.units}
        retire = set(record.retire_unit_ids)
        current = _current_version(connection, record.dataset)
        # F5 续：已发布版本的任何变化都必须显式声明 change_kind，省略类型不能跳过下列检查。
        # 首版（本集尚无版本）可以只有新增、不写类型。
        if current is not None and kind is None:
            raise LedgerConflict(
                f"{record.dataset} 已有版本 {current}，批次 {record.batch_id} 必须声明 change_kind"
            )
        if kind == "expand" and retire:
            raise LedgerConflict(
                f"扩容批次不能退役任何单元（本批退役 {sorted(retire)}）；"
                "需要替换请用 equivalent_replacement"
            )
        if kind == "equivalent_replacement":
            if record.dataset in PUBLIC_DATASETS:
                raise LedgerConflict(
                    f"{record.dataset} 为 PUBLIC 数据，不走 PRIVATE 等量换血通道；"
                    "PUBLIC 调整须按公开数据集流程另行确认"
                )
            if len(incoming) != len(retire):
                raise LedgerConflict(
                    f"等量替换必须退役与新增同数量：退役 {len(retire)}、新增 {len(incoming)}"
                )
            if incoming & retire:
                raise LedgerConflict("等量替换的新增集合不能与退役集合重叠；修订请用 gold_revision")
        if kind == "gold_revision" and not retire:
            raise LedgerConflict("金标准修订必须用 retire_unit_ids 指明被替换的旧单元")
        if kind == "retire" and incoming:
            raise LedgerConflict("退役批次不能同时新增单元；需要替换请用 equivalent_replacement")
        row = connection.execute(
            "SELECT previous_version, change_kind FROM versions WHERE dataset = ? AND version = ?",
            (record.dataset, record.version),
        ).fetchone()
        if row is None:
            # 首次入账：声明了上一版本就必须是本集当前版本（版本链由 _ensure_version 登记）。
            if record.previous_version is None:
                if retire:
                    raise LedgerConflict("首版不能退役既有单元")
                if kind == "gold_revision":
                    raise LedgerConflict("首版没有可修订的旧单元")
                if current is not None:
                    raise LedgerConflict(
                        f"{record.dataset} 已有版本 {current}，新批次必须声明 previous_version"
                    )
                return
            if current is None or record.previous_version != current:
                raise LedgerConflict(
                    f"{record.dataset} 只能基于当前版本 {current!r} 继承（收到 {record.previous_version!r}）"
                )
            if kind is not None:
                expected = REQUIRED_VERSION_BUMP[kind]
                bump = _bump_kind(record.previous_version, record.version)
                if bump != expected:
                    raise LedgerConflict(
                        f"{kind} 要求按 {expected} 递增版本"
                        f"（{record.previous_version} → {record.version} 实为 {bump}）"
                    )
            return
        stored_previous = row["previous_version"]
        # F3 续：版本一经入账即冻结。再向同一版本提交（无论是否已是历史版本）一律拒绝，
        # 避免旧快照被 DELETE/重建后只剩最后一批成员；后续变化请走新版本。
        raise LedgerConflict(
            f"{record.dataset} {record.version} 已入账并冻结（基于 {stored_previous!r}）；"
            "追加成员或修改快照请新建版本"
            + (
                f"（当前版本 {current}）"
                if current is not None and current != record.version
                else ""
            )
        )

    def _check_ids(self, connection: sqlite3.Connection, record: BatchRecord) -> None:
        assert record.dataset is not None
        retire = set(record.retire_unit_ids)
        for unit_id in record.retire_unit_ids:
            row = connection.execute(
                "SELECT status FROM unit_states WHERE dataset = ? AND unit_id = ? AND status = ?",
                (record.dataset, unit_id, SETTLED),
            ).fetchone()
            if row is None:
                raise LedgerConflict(f"待退役单元不在当前有效规模中：{unit_id}")
        for unit in record.units:
            row = connection.execute(
                "SELECT content_sha256 FROM unit_states WHERE dataset = ? AND unit_id = ?"
                " AND status = ?",
                (unit.dataset, unit.unit_id, SETTLED),
            ).fetchone()
            if row is None:
                continue
            # 同一事务内“退役后按新内容重新入账”是允许的；内容相同则等于既没退役又没变更，拒绝。
            if unit.unit_id in retire and row["content_sha256"] != unit.content_sha256:
                continue
            raise LedgerConflict(
                f"unit_id {unit.unit_id} 已在当前有效规模中；跨版本引用请用 derived_from"
            )

    def _check_capacity(
        self,
        connection: sqlite3.Connection,
        record: BatchRecord,
        quotas: dict[str, int] | None,
    ) -> None:
        assert record.dataset is not None
        incoming = {unit.unit_id for unit in record.units}
        retire = set(record.retire_unit_ids)
        current = self._count(connection, record.dataset, SETTLED)
        net_add = len(incoming - retire)
        net_retire = len(retire - incoming)
        after = current + net_add - net_retire
        # F2：会增加正式有效规模的批次必须带配额；不能靠省略参数绕过已设上限。
        # 净变化按“集合”算：退役后重新入账的同一编号不算新增，因此等量替换不会先撞上限。
        if net_add > 0 and quotas is None:
            raise QuotaExceeded("本批会新增正式有效单元，必须提供配额文件（quotas）以便核对上限")
        if quotas is not None:
            quota = quotas.get(record.dataset)
            if quota is None:
                raise QuotaExceeded(f"配额文件未覆盖 {record.dataset}，无法核对")
            if after > quota:
                raise QuotaExceeded(
                    f"{record.dataset} 正常新增会超出配额：{current} + {net_add} > {quota}"
                )
        if after < 0:
            raise LedgerError(
                f"{record.dataset} 退役数量超过现有有效规模：{net_retire} > {current}"
            )

    # ------------------------------------------------------------------ 查询
    def _count(self, connection: sqlite3.Connection, dataset: str, status: str) -> int:
        row = connection.execute(
            "SELECT COUNT(*) AS n FROM unit_states WHERE dataset = ? AND status = ?",
            (dataset, status),
        ).fetchone()
        return int(row["n"])

    def effective_units(
        self, dataset: str, batch_id: str | None = None, version: str | None = None
    ) -> list[dict[str, Any]]:
        """当前有效单元明细；可按入账批次或按历史版本快照区分来源。"""
        if version is not None:
            return self.version_units(dataset, version)
        sql = (
            "SELECT unit_id, dataset, content_sha256, batch_id, review, status FROM unit_states"
            " WHERE dataset = ? AND status = ?"
        )
        args: list[Any] = [dataset, SETTLED]
        if batch_id is not None:
            sql += " AND batch_id = ?"
            args.append(batch_id)
        sql += " ORDER BY unit_id"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def version_units(self, dataset: str, version: str) -> list[dict[str, Any]]:
        """某版本入账时点的有效单元快照（含内容指纹与审核证据），不受后续退役/修订影响。"""
        rows = self._connection.execute(
            "SELECT unit_id, dataset, content_sha256, batch_id, review FROM version_units"
            " WHERE dataset = ? AND version = ? ORDER BY unit_id",
            (dataset, version),
        ).fetchall()
        return [dict(row) for row in rows]

    def versions(self, dataset: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT dataset, version, previous_version, change_kind, batch_id, reason, created_at"
            " FROM versions WHERE dataset = ?",
            (dataset,),
        ).fetchall()
        return sorted(
            (dict(row) for row in rows),
            key=lambda row: _parse_version(str(row["version"])),
        )

    def effective_counts(self) -> dict[str, int]:
        """当前有效单元数（逐集；一次只读事务内取同一快照，可从明细独立重算）。"""
        with self._snapshot() as connection:
            rows = connection.execute(
                "SELECT dataset, COUNT(*) AS n FROM unit_states WHERE status = ? GROUP BY dataset",
                (SETTLED,),
            ).fetchall()
        seen = {str(row["dataset"]): int(row["n"]) for row in rows}
        return {dataset: seen.get(dataset, 0) for dataset in DATASETS}

    def effective_total(self) -> int:
        return sum(self.effective_counts().values())

    def history(self, dataset: str | None = None) -> list[dict[str, Any]]:
        """历史交付记录（草案、失败、正式批次），与当前有效规模分开。"""
        sql = (
            "SELECT batch_id, batch_sha256, state, mode, dataset, version, previous_version,"
            " change_kind, created_at FROM batches"
        )
        args: Sequence[Any] = ()
        if dataset is not None:
            sql += " WHERE dataset = ?"
            args = (dataset,)
        sql += " ORDER BY created_at, batch_id, batch_sha256"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def retired_units(self, dataset: str) -> list[dict[str, Any]]:
        """当前已退役单元（同一编号多次修订时只显示最近一次退役）。"""
        rows = self._connection.execute(
            "SELECT unit_id, content_sha256, batch_id, updated_at FROM unit_states"
            " WHERE dataset = ? AND status = ? ORDER BY unit_id",
            (dataset, RETIRED),
        ).fetchall()
        return [dict(row) for row in rows]

    def retirement_history(self, dataset: str, unit_id: str | None = None) -> list[dict[str, Any]]:
        """多代退役历史：每次退役一条，保留当时的编号、内容指纹与审核证据。"""
        sql = (
            "SELECT unit_id, content_sha256, batch_id, review, created_at"
            " FROM unit_retirements WHERE dataset = ?"
        )
        args: list[Any] = [dataset]
        if unit_id is not None:
            sql += " AND unit_id = ?"
            args.append(unit_id)
        sql += " ORDER BY seq"
        return [dict(row) for row in self._connection.execute(sql, args)]

    def revision_history(self, dataset: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT unit_id, content_sha256, batch_id, review, created_at, retired_by_batch,"
            " retired_at FROM unit_revision_history WHERE dataset = ? ORDER BY seq",
            (dataset,),
        ).fetchall()
        return [dict(row) for row in rows]

    def batch_record(self, batch_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM batches WHERE batch_id = ? ORDER BY created_at DESC LIMIT 1", (batch_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def batch_units(self, batch_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT unit_id, dataset, content_sha256, derived_from, evidence FROM batch_units"
            " WHERE batch_id = ? ORDER BY unit_id",
            (batch_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def ledger_fact(self, batch_sha256: str) -> dict[str, Any] | None:
        """按批次指纹读取台账事实（只读）：状态、模式、对象与逐单元内容指纹。

        S5 恢复用它做**精确**对账：只有同一指纹、released、official 且单元一致的批次
        才算放行事实；仅 batch_id 相同不构成事实。
        """
        row = self._connection.execute(
            "SELECT batch_id, state, mode, dataset, version, previous_version, change_kind"
            " FROM batches WHERE batch_sha256 = ?",
            (batch_sha256,),
        ).fetchone()
        if row is None:
            return None
        fact = dict(row)
        fact["batch_sha256"] = batch_sha256
        fact["units"] = [
            {"unit_id": str(unit["unit_id"]), "content_sha256": str(unit["content_sha256"])}
            for unit in self._connection.execute(
                "SELECT unit_id, content_sha256 FROM batch_units WHERE batch_sha256 = ?"
                " ORDER BY unit_id",
                (batch_sha256,),
            )
        ]
        return fact

    def batch_sha256s(self, batch_id: str) -> list[str]:
        """该批次在台账中的实际入账指纹（恢复时可跨进程核对，不依赖调用方预览值）。"""
        return [
            str(row["batch_sha256"])
            for row in self._connection.execute(
                "SELECT batch_sha256 FROM batches WHERE batch_id = ? ORDER BY created_at",
                (batch_id,),
            )
        ]

    @staticmethod
    def expected_batch_sha256(record: BatchRecord) -> str:
        """按与入账相同的规则计算批次指纹（供外部在提交前登记，提交中断后对账）。"""
        return compute_batch_sha256(record)

    def receipt(self, batch_sha256: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT receipt FROM batch_receipts WHERE batch_sha256 = ?", (batch_sha256,)
        ).fetchone()
        return None if row is None else dict(json.loads(str(row["receipt"])))

    def audit_events(self, event: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT seq, at, event, batch_id, detail FROM audit_log"
        args: Sequence[Any] = ()
        if event is not None:
            sql += " WHERE event = ?"
            args = (event,)
        sql += " ORDER BY seq"
        return [dict(row) for row in self._connection.execute(sql, args)]


def _current_version(connection: sqlite3.Connection, dataset: str) -> str | None:
    rows = connection.execute(
        "SELECT version, previous_version FROM versions WHERE dataset = ?", (dataset,)
    ).fetchall()
    if not rows:
        return None
    child = {str(row["previous_version"]) for row in rows if row["previous_version"] is not None}
    leaves = [str(row["version"]) for row in rows if str(row["version"]) not in child]
    if len(leaves) != 1:
        raise LedgerError(f"{dataset} 的有效版本链不唯一：{sorted(leaves)}")
    return leaves[0]


def _parse_version(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def _bump_kind(previous: str, current: str) -> str:
    """按语义化版本判断递增级别：major / minor / patch（不合规递增返回 invalid）。"""
    old = _parse_version(previous)
    new = _parse_version(current)
    if new <= old:
        return "not-increasing"
    if new[0] != old[0]:
        return "major" if (new[1], new[2]) == (0, 0) else "invalid"
    if new[1] != old[1]:
        return "minor" if new[2] == 0 else "invalid"
    return "patch"


def compute_intent_sha256(record: BatchRecord) -> str:
    """业务意图指纹：只含会影响有效规模的部分（批次、版本、退役对象）。

    同批次重试时单元集合可能因审核差异而变化，但版本与退役对象不变，
    因此可以识别“重放”而不是把它当成内容冲突。
    """
    payload = {
        "batch_id": record.batch_id,
        "dataset": record.dataset,
        "version": record.version,
        "previous_version": record.previous_version,
        "retire_unit_ids": sorted(record.retire_unit_ids),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def preview_record(
    record: BatchRecord, ledger: Ledger, *, quotas: dict[str, int] | None, mode: str
) -> dict[str, Any]:
    """草案预检：用与正式入账同一套规则做不写库的检查，返回可执行性与拦截原因。"""
    if record.state != "draft":
        return {"executable": True, "problems": ["非草案批次：按正式入账流程提交"]}
    released = BatchRecord(
        batch_id=record.batch_id,
        state="released",
        units=record.units,
        unit_count=record.unit_count,
        dataset=record.dataset,
        version=record.version,
        previous_version=record.previous_version,
        change_kind=record.change_kind,
        retire_unit_ids=tuple(record.retire_unit_ids),
        review=record.review,
        reason=record.reason,
    )
    problems: list[str] = []
    try:
        ledger._validate(released, quotas, mode)
        with ledger._snapshot() as connection:
            if released.dataset is not None and released.version is not None:
                ledger._check_change_rules(connection, released)
            ledger._check_ids(connection, released)
            ledger._check_capacity(connection, released, quotas)
    except LedgerError as error:
        problems.append(str(error))
    return {
        "executable": not problems,
        "batch_id": record.batch_id,
        "dataset": record.dataset,
        "version": record.version,
        "change_kind": record.change_kind,
        "units": len(record.units),
        "retire": len(record.retire_unit_ids),
        "problems": problems,
    }


def _now() -> str:
    """ISO-8601 UTC 时间戳，保留微秒：同秒内的多次提交也能按字符串比较出先后。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def load_batch(payload: dict[str, Any]) -> BatchRecord:
    """从 JSON 样例构造 BatchRecord（样例即接口，用户只改输入不改源码）。

    F6：字段类型保留原样交给 ``UnitEntry`` / ``BatchRecord`` 校验，不做 ``str()`` 兜底，
    避免缺失键被转换成字符串 ``"None"`` 后当作合法指纹入账。
    """
    if not isinstance(payload, dict):
        raise InvalidEntry("批次输入必须是 JSON 对象")
    raw_units = payload.get("units")
    if raw_units is None:
        raw_units = []
    if not isinstance(raw_units, list):
        raise InvalidEntry("units 必须是数组")
    units: list[UnitEntry] = []
    for index, item in enumerate(raw_units):
        if not isinstance(item, dict):
            raise InvalidEntry(f"units[{index}] 必须是 JSON 对象")
        for key in ("unit_id", "dataset", "content_sha256"):
            if key not in item:
                raise InvalidEntry(f"units[{index}] 缺少必填字段 {key}")
        derived = item.get("derived_from")
        if derived is None:
            derived = []
        if not isinstance(derived, list) or not all(isinstance(value, str) for value in derived):
            raise InvalidEntry(f"units[{index}] 的 derived_from 必须是字符串数组")
        evidence = item.get("evidence")
        if evidence is None:
            evidence = {}
        if not isinstance(evidence, dict):
            raise InvalidEntry(f"units[{index}] 的 evidence 必须是 JSON 对象")
        units.append(
            UnitEntry(
                unit_id=item["unit_id"],
                dataset=item["dataset"],
                content_sha256=item["content_sha256"],
                derived_from=tuple(derived),
                evidence=evidence,
            )
        )
    retire = payload.get("retire_unit_ids")
    if retire is None:
        retire = []
    if not isinstance(retire, list) or not all(isinstance(value, str) for value in retire):
        raise InvalidEntry("retire_unit_ids 必须是字符串数组")
    review = payload.get("review")
    if review is None:
        review = {}
    if not isinstance(review, dict):
        raise InvalidEntry("review 必须是 JSON 对象")
    reason = payload.get("reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        raise InvalidEntry("reason 必须是字符串")
    return BatchRecord(
        batch_id=payload.get("batch_id"),  # type: ignore[arg-type]  # 运行时由 __post_init__ 校验
        state=payload.get("state"),  # type: ignore[arg-type]
        units=tuple(units),
        unit_count=payload.get("unit_count"),
        dataset=payload.get("dataset"),
        version=payload.get("version"),
        previous_version=payload.get("previous_version"),
        change_kind=payload.get("change_kind"),
        retire_unit_ids=tuple(retire),
        review=review,
        reason=reason,
    )


def load_quotas(payload: dict[str, Any]) -> dict[str, int]:
    """从配置快照读取 dataset → units（只取台账需要的两项，不解释其他段）。"""
    datasets = payload.get("datasets")
    if not isinstance(datasets, dict):
        raise InvalidEntry("配额文件缺少 datasets")
    quotas: dict[str, int] = {}
    for name, entry in datasets.items():
        if not isinstance(entry, dict) or type(entry.get("units")) is not int:
            raise InvalidEntry(f"配额 {name} 的 units 必须是整数")
        quotas[str(name)] = int(entry["units"])
    return quotas


def mock_review(evidence_id: str, *, strategy: str = MOCK_STRATEGIES[0]) -> dict[str, Any]:
    """构造一份**模拟**审核证据（只在 mode=mock 账本有效；不读写任何正式审核材料）。"""
    digest = hashlib.sha256(f"mock-review:{evidence_id}:{strategy}".encode()).hexdigest()
    return {
        "verified": True,
        "strategy": strategy,
        "reference": f"{evidence_id}:{digest}",
        "verified_at": "2026-10-31T00:00:00Z",
        "note": "模拟证据：不是真实 S3/S4 审核",
    }


def make_unit(dataset: str, number: int, *, content: str = "", evidence: bool = True) -> UnitEntry:
    """构造一个样例单元：内容指纹由内容决定，便于构造一致明细。"""
    unit_id = f"{dataset}-{number:04d}"
    digest = hashlib.sha256(f"{unit_id}:{content}".encode()).hexdigest()
    return UnitEntry(
        unit_id=unit_id,
        dataset=dataset,
        content_sha256=digest,
        evidence={"source": "demo-fixture"} if evidence else {},
    )


def seed_units(dataset: str, start: int, count: int) -> list[UnitEntry]:
    return [make_unit(dataset, start + offset) for offset in range(count)]


def summarize(ledger: Ledger, quota_map: Iterable[str] = DATASETS) -> dict[str, Any]:
    """汇总视图：当前有效规模与配额、历史条数分开呈现（同一只读快照）。"""
    names = list(quota_map)
    with ledger._snapshot() as connection:
        counts = {name: ledger._count(connection, name, SETTLED) for name in names}
        history_batches = int(
            connection.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"]
        )
        current_versions = {
            name: _current_version(connection, name)
            for name in names
            if counts[name] > 0 and _current_version(connection, name) is not None
        }
    return {
        "mode": ledger.mode,
        "effective_total": sum(counts.values()),
        "effective_counts": counts,
        "history_batches": history_batches,
        "current_versions": current_versions,
    }


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def slug(value: str) -> str:
    """只用于演示目录命名，不参与业务判定。"""
    return re.sub(r"[^0-9A-Za-z_-]+", "-", value)
