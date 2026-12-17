"""Evaluation-harness domain (2026-12-01 ER diagram): intake, dataset, run, result, report, EvalAgent.

Additive only: 23 new tables with BIGINT autoincrement keys. No existing
annotation-domain table is altered.
"""
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, now

_BigInt = BigInteger()


class EvalHarnessBase(Base):
    __abstract__ = True
    id: Mapped[int] = mapped_column(_BigInt, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


# ---------- 接入管理（intake） ----------

class TestedSystem(EvalHarnessBase):
    __tablename__ = "tested_system"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(32))


class AppUser(EvalHarnessBase):
    __tablename__ = "app_user"
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    password: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str | None] = mapped_column(String(32))


class Adapter(EvalHarnessBase):
    __tablename__ = "adapter"
    system_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("tested_system.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)


class AdapterProbe(EvalHarnessBase):
    __tablename__ = "adapter_probe"
    adapter_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("adapter.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str | None] = mapped_column(String(16))
    detail: Mapped[str | None] = mapped_column(Text)


# ---------- 数据集管理（dataset） ----------

class Corpus(EvalHarnessBase):
    __tablename__ = "corpus"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str | None] = mapped_column(String(16))
    file_ref: Mapped[str | None] = mapped_column(String(512))
    doc_count: Mapped[int | None] = mapped_column(Integer)


class Dataset(EvalHarnessBase):
    __tablename__ = "dataset"
    corpus_id: Mapped[int | None] = mapped_column(
        _BigInt, ForeignKey("corpus.id"), index=True)  # ER 关系3连线落实
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))


class DatasetVersion(EvalHarnessBase):
    __tablename__ = "dataset_version"
    dataset_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("dataset.id"), nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str | None] = mapped_column(String(16))


class QuestionSource(EvalHarnessBase):
    __tablename__ = "question_source"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))


class DatasetVersionQuestion(EvalHarnessBase):
    __tablename__ = "dataset_version_question"
    dataset_version_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("dataset_version.id"), nullable=False, index=True)
    question_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("question_source.id"), nullable=False, index=True)
    membership_status: Mapped[str | None] = mapped_column(String(16))


# ---------- 测评执行（execution） ----------

class EvalTask(EvalHarnessBase):
    __tablename__ = "eval_task"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))


class EvalRun(EvalHarnessBase):
    __tablename__ = "eval_run"
    task_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_task.id"), nullable=False, index=True)
    system_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("tested_system.id"), nullable=False, index=True)
    adapter_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("adapter.id"), nullable=False, index=True)
    batch_no: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(16))


class EvalRunDataset(EvalHarnessBase):
    __tablename__ = "eval_run_dataset"
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)
    dataset_version_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("dataset_version.id"), nullable=False, index=True)


class RunLog(Base):
    __tablename__ = "run_log"
    id: Mapped[int] = mapped_column(_BigInt, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)
    ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    level: Mapped[str | None] = mapped_column(String(8))
    message: Mapped[str | None] = mapped_column(Text)


# ---------- 结果与分析（result & analysis） ----------

class MetricDefinition(EvalHarnessBase):
    __tablename__ = "metric_definition"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(String(32))
    target_value: Mapped[float | None] = mapped_column(Numeric(10, 4))
    higher_is_better: Mapped[bool | None] = mapped_column(Boolean)
    status: Mapped[str | None] = mapped_column(String(16))


class RunMetric(EvalHarnessBase):
    __tablename__ = "run_metric"
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)
    metric_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("metric_definition.id"), nullable=False, index=True)
    value: Mapped[float | None] = mapped_column(Numeric(10, 4))
    status: Mapped[str | None] = mapped_column(String(16))


class QuestionResult(EvalHarnessBase):
    __tablename__ = "question_result"
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)
    question_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("question_source.id"), nullable=False, index=True)
    dataset_version_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("dataset_version.id"), nullable=False, index=True)
    score: Mapped[float | None] = mapped_column(Numeric(10, 4))
    confidence: Mapped[float | None] = mapped_column(Numeric(10, 4))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error_message: Mapped[str | None] = mapped_column(Text)
    request_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    retrieved_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    judge_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)


# ---------- 报告（report） ----------

class Report(EvalHarnessBase):
    __tablename__ = "report"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))


class ReportRun(EvalHarnessBase):
    __tablename__ = "report_run"
    report_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("report.id"), nullable=False, index=True)
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)


class AnomalyEvent(EvalHarnessBase):
    __tablename__ = "anomaly_event"
    run_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("eval_run.id"), nullable=False, index=True)
    metric_id: Mapped[int | None] = mapped_column(
        _BigInt, ForeignKey("metric_definition.id"), index=True)
    system_id: Mapped[int | None] = mapped_column(
        _BigInt, ForeignKey("tested_system.id"), index=True)
    detected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    severity: Mapped[str | None] = mapped_column(String(16))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    related_change: Mapped[str | None] = mapped_column(Text)
    attribution_class: Mapped[str | None] = mapped_column(String(64))


# ---------- EvalAgent ----------

class EvalagentLoop(EvalHarnessBase):
    __tablename__ = "evalagent_loop"
    loop_no: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str | None] = mapped_column(String(16))
    problem_title: Mapped[str | None] = mapped_column(String(256))
    problem_description: Mapped[str | None] = mapped_column(Text)
    benefit_pp: Mapped[float | None] = mapped_column(Numeric(6, 2))
    conclusion: Mapped[str | None] = mapped_column(Text)


class EvalagentChangeOrder(EvalHarnessBase):
    __tablename__ = "evalagent_change_order"
    loop_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("evalagent_loop.id"), nullable=False, index=True)
    change_no: Mapped[str | None] = mapped_column(String(64))
    change_target: Mapped[str | None] = mapped_column(String(256))
    summary: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    expected_benefit: Mapped[str | None] = mapped_column(Text)
    rollback_plan: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))


class EvalagentActivity(Base):
    __tablename__ = "evalagent_activity"
    id: Mapped[int] = mapped_column(_BigInt, primary_key=True, autoincrement=True)
    loop_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("evalagent_loop.id"), nullable=False, index=True)
    ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stage: Mapped[str | None] = mapped_column(String(32))
    task_type: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(Text)


class EvalagentArchive(Base):
    __tablename__ = "evalagent_archive"
    id: Mapped[int] = mapped_column(_BigInt, primary_key=True, autoincrement=True)
    loop_id: Mapped[int] = mapped_column(
        _BigInt, ForeignKey("evalagent_loop.id"), nullable=False, index=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    benefit_pp: Mapped[float | None] = mapped_column(Numeric(6, 2))
    conclusion: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(16))
