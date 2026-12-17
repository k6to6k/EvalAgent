"""批次目录与 S1 状态机；状态历史追加记录，不覆盖历史事件。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from openkb_eval.datasets.builder.errors import BatchStateError
from openkb_eval.datasets.builder.io import read_json, write_json_atomic

BATCH_ID_PATTERN = re.compile(r"^B-(\d{4})-(\d{2})-(\d{2})$")
# 组长目录方案（2026-11-17）：run/ 放中间产物、repo/ 放考卷、benchmarks/corpus/ 放原料。
# 历史常量保留，供 data/ 兼容路径与既有测试引用。
STAGE_DIRECTORIES = ("corpus_pool", "candidates", "verified", "labeled", "releases", "quarantine")
# 组长方案中的新顶层目录（相对仓库根）。
RUN_DIRECTORY = "run"
REPO_DIRECTORY = "repo"


class BatchStatus(str, Enum):
    """本批次当前可达状态；后续阶段只能在前序完成后开启。"""

    CREATED = "created"
    S1_RUNNING = "s1_running"
    S1_COMPLETED = "s1_completed"
    S1_FAILED = "s1_failed"


class StageStatus(str, Enum):
    """单阶段执行状态。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class StateEvent(BaseModel):
    """一次状态变更的审计事件。"""

    model_config = ConfigDict(extra="forbid")

    from_status: BatchStatus | None
    to_status: BatchStatus
    at: datetime
    operator: str
    reason: str = ""


class StageRecord(BaseModel):
    """阶段时间、计数与质量信息。"""

    model_config = ConfigDict(extra="forbid")

    status: StageStatus = StageStatus.PENDING
    started_at: datetime | None = None
    finished_at: datetime | None = None
    item_count: int = Field(default=0, ge=0)
    pass_rate: float | None = Field(default=None, ge=0, le=1)
    failure_code: str = ""


class BatchRecord(BaseModel):
    """单个批次的当前状态及不可变历史。"""

    model_config = ConfigDict(extra="forbid")

    batch_id: str
    status: BatchStatus
    created_at: datetime
    updated_at: datetime
    stages: dict[str, StageRecord]
    history: list[StateEvent]


class BatchStateFile(BaseModel):
    """磁盘状态文件的版本化结构。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    batches: dict[str, BatchRecord] = Field(default_factory=dict)


def validate_batch_id(batch_id: str) -> str:
    """校验 B-YYYY-MM-DD 格式及真实日期，防止目录穿越。"""
    match = BATCH_ID_PATTERN.fullmatch(batch_id)
    if match is None:
        raise BatchStateError("batch_id 必须为 B-YYYY-MM-DD")
    try:
        datetime.strptime(batch_id, "B-%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError as exc:
        raise BatchStateError("batch_id 中的日期不存在") from exc
    return batch_id


def utc_now() -> datetime:
    """返回带时区的 UTC 时间。"""
    return datetime.now(UTC)


class PipelineLayout:
    """管线运行产物目录（组长目录方案：run/ 放中间产物）。

    data_root 参数为运行产物根目录；新配置应指向 run/，历史 data/ 路径
    仍兼容以避免一次性破坏既有批次与测试。各段只写自己的子目录。
    """

    LEGACY_STAGE_DIRECTORIES = STAGE_DIRECTORIES
    RUN_STAGE_DIRECTORIES = STAGE_DIRECTORIES

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root

    def initialize(self) -> None:
        """创建运行期目录，不在这里存放真实语料或题目。"""
        (self.data_root / "_meta").mkdir(parents=True, exist_ok=True)
        for name in self.RUN_STAGE_DIRECTORIES:
            (self.data_root / name).mkdir(parents=True, exist_ok=True)

    def s1_batch_dir(self, batch_id: str) -> Path:
        """返回 S1 批次目录。"""
        validate_batch_id(batch_id)
        return self.data_root / "corpus_pool" / batch_id


class BatchStateStore:
    """基于原子文件替换的批次状态存储。"""

    def __init__(self, data_root: Path) -> None:
        self.path = data_root / "_meta" / "batch_state.json"

    def _load(self) -> BatchStateFile:
        if not self.path.exists():
            return BatchStateFile()
        try:
            return BatchStateFile.model_validate(read_json(self.path))
        except Exception as exc:
            raise BatchStateError("批次状态文件损坏或结构不兼容") from exc

    def create(self, batch_id: str, operator: str, now: datetime | None = None) -> BatchRecord:
        """创建新批次；同名批次拒绝覆盖，确保重跑使用新批次或显式恢复流程。"""
        validate_batch_id(batch_id)
        if not operator.strip():
            raise BatchStateError("operator 不能为空")
        state = self._load()
        if batch_id in state.batches:
            raise BatchStateError(f"批次已存在：{batch_id}")
        timestamp = now or utc_now()
        if timestamp.tzinfo is None:
            raise BatchStateError("状态时间必须包含时区")
        record = BatchRecord(
            batch_id=batch_id,
            status=BatchStatus.CREATED,
            created_at=timestamp,
            updated_at=timestamp,
            stages={name: StageRecord() for name in ("S1", "S2", "S3", "S4", "S5")},
            history=[
                StateEvent(
                    from_status=None,
                    to_status=BatchStatus.CREATED,
                    at=timestamp,
                    operator=operator,
                )
            ],
        )
        state.batches[batch_id] = record
        write_json_atomic(self.path, state)
        return record

    def _transition(
        self,
        batch_id: str,
        expected: tuple[BatchStatus, ...],
        target: BatchStatus,
        operator: str,
        stage_status: StageStatus,
        now: datetime | None,
        reason: str = "",
        item_count: int | None = None,
        pass_rate: float | None = None,
    ) -> BatchRecord:
        state = self._load()
        record = state.batches.get(batch_id)
        if record is None:
            raise BatchStateError(f"批次不存在：{batch_id}")
        if record.status not in expected:
            raise BatchStateError(
                f"批次 {batch_id} 不允许从 {record.status.value} 转为 {target.value}"
            )
        timestamp = now or utc_now()
        if timestamp.tzinfo is None:
            raise BatchStateError("状态时间必须包含时区")
        previous = record.status
        stage = record.stages["S1"]
        stage.status = stage_status
        if stage_status is StageStatus.RUNNING:
            stage.started_at = timestamp
            stage.finished_at = None
            stage.failure_code = ""
        else:
            stage.finished_at = timestamp
            if reason:
                stage.failure_code = reason
        if item_count is not None:
            stage.item_count = item_count
        if pass_rate is not None:
            stage.pass_rate = pass_rate
        record.status = target
        record.updated_at = timestamp
        record.history.append(
            StateEvent(
                from_status=previous,
                to_status=target,
                at=timestamp,
                operator=operator,
                reason=reason,
            )
        )
        write_json_atomic(self.path, state)
        return record

    def start_s1(self, batch_id: str, operator: str, now: datetime | None = None) -> BatchRecord:
        """仅允许新建批次启动 S1；重试需由上层显式新建批次。"""
        return self._transition(
            batch_id,
            (BatchStatus.CREATED,),
            BatchStatus.S1_RUNNING,
            operator,
            StageStatus.RUNNING,
            now,
        )

    def complete_s1(
        self,
        batch_id: str,
        operator: str,
        item_count: int,
        now: datetime | None = None,
    ) -> BatchRecord:
        """在四份产物全部落盘后关闭 S1。"""
        if item_count < 1:
            raise BatchStateError("S1 完成时种子数必须大于零")
        return self._transition(
            batch_id,
            (BatchStatus.S1_RUNNING,),
            BatchStatus.S1_COMPLETED,
            operator,
            StageStatus.COMPLETED,
            now,
            item_count=item_count,
            pass_rate=1.0,
        )

    def fail_s1(
        self, batch_id: str, operator: str, reason: str, now: datetime | None = None
    ) -> BatchRecord:
        """记录机器可读失败类别，不写语料或异常堆栈；重复失败记录幂等。"""
        state = self._load()
        record = state.batches.get(batch_id)
        if record is not None and record.status is BatchStatus.S1_FAILED:
            return record
        safe_reason = reason if reason.strip() else "S1_FAILED"
        # 产物落盘后还要经过 CLI 回读；验收失败必须能留下真实失败状态，
        # 不能因为曾经写过 completed 就阻断 S1_READBACK_REJECTED。
        allowed_from = (
            (BatchStatus.S1_RUNNING, BatchStatus.S1_COMPLETED)
            if safe_reason == "S1_READBACK_REJECTED"
            else (BatchStatus.S1_RUNNING,)
        )
        return self._transition(
            batch_id,
            allowed_from,
            BatchStatus.S1_FAILED,
            operator,
            StageStatus.FAILED,
            now,
            reason=safe_reason,
        )
